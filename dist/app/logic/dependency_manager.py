"""
Dependency Manager - On-demand FFMPEG installation
Keeps the app lightweight by downloading FFMPEG only when needed for MP3 export.
"""
import os
import platform
import subprocess
import sys
import requests
import zipfile
import shutil
from pathlib import Path
from typing import Callable, Optional

# Determine base directory (project root)
if getattr(sys, 'frozen', False):
    # Running as compiled executable
    BASE_DIR = Path(sys.executable).parent
else:
    # Running as script
    BASE_DIR = Path(__file__).parent.parent.parent

BIN_DIR = BASE_DIR / "bin"
IS_WINDOWS = sys.platform == "win32"
_SUFFIX = ".exe" if IS_WINDOWS else ""
FFMPEG_EXE = BIN_DIR / f"ffmpeg{_SUFFIX}"
FFPROBE_EXE = BIN_DIR / f"ffprobe{_SUFFIX}"

# Stable FFMPEG build from Gyan.dev (Windows) and Martin Riedl static builds (macOS)
FFMPEG_DOWNLOAD_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
MACOS_FFMPEG_BASE_URL = "https://ffmpeg.martin-riedl.de/redirect/latest/macos"

class FFMPEGInstaller:
    """Handles automatic FFMPEG download and installation"""
    
    def __init__(self, progress_callback: Optional[Callable[[int, int, str], None]] = None):
        """
        Args:
            progress_callback: Function called with (downloaded_bytes, total_bytes, status_message)
        """
        self.progress_callback = progress_callback
    
    def check_installed(self) -> bool:
        """Check if FFMPEG binaries are already installed"""
        return bool(get_ffmpeg_path() and get_ffprobe_path())
    
    def install(self) -> tuple[bool, Optional[str]]:
        """
        Download and install FFMPEG binaries.
        
        Returns:
            (success: bool, error_message: Optional[str])
        """
        if not IS_WINDOWS:
            if self.check_installed():
                self._update_progress(1, 1, "Using system FFMPEG")
                return True, None
            if sys.platform == "darwin":
                return self._install_macos()
            return False, "FFmpeg required for MP3. Install via package manager (Linux: 'sudo apt install ffmpeg')."

        try:
            # 1. Create bin directory
            BIN_DIR.mkdir(exist_ok=True)
            
            # 2. Download FFMPEG zip
            self._update_progress(0, 0, "Connecting to download server...")
            
            temp_zip = BIN_DIR / "ffmpeg_temp.zip"
            
            response = requests.get(FFMPEG_DOWNLOAD_URL, stream=True, timeout=30)
            response.raise_for_status()
            
            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0
            
            with open(temp_zip, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        self._update_progress(downloaded, total_size, "Downloading FFMPEG...")
            
            # 3. Extract binaries
            self._update_progress(0, 1, "Extracting binaries...")
            
            with zipfile.ZipFile(temp_zip, 'r') as zip_ref:
                # Find the ffmpeg.exe and ffprobe.exe inside the zip
                # They are usually in a structure like: ffmpeg-X.X.X-essentials_build/bin/ffmpeg.exe
                ffmpeg_found = False
                ffprobe_found = False
                
                for file_info in zip_ref.namelist():
                    if file_info.endswith('bin/ffmpeg.exe'):
                        # Extract directly to our bin folder
                        with zip_ref.open(file_info) as source, open(FFMPEG_EXE, 'wb') as target:
                            shutil.copyfileobj(source, target)
                        ffmpeg_found = True
                    elif file_info.endswith('bin/ffprobe.exe'):
                        with zip_ref.open(file_info) as source, open(FFPROBE_EXE, 'wb') as target:
                            shutil.copyfileobj(source, target)
                        ffprobe_found = True
                    
                    if ffmpeg_found and ffprobe_found:
                        break
            
            # 4. Cleanup
            temp_zip.unlink(missing_ok=True)
            
            # 5. Verify installation
            if not (FFMPEG_EXE.exists() and FFPROBE_EXE.exists()):
                return False, "Failed to extract FFMPEG binaries"
            
            self._update_progress(1, 1, "Installation complete!")
            return True, None
            
        except requests.exceptions.RequestException as e:
            return False, f"Download failed: {str(e)}"
        except zipfile.BadZipFile:
            temp_zip.unlink(missing_ok=True)
            return False, "Downloaded file is corrupted"
        except Exception as e:
            return False, f"Installation error: {str(e)}"

    def _install_macos(self) -> tuple[bool, Optional[str]]:
        """Download static macOS ffmpeg + ffprobe binaries into BIN_DIR."""
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
        tools = []
        if not get_ffmpeg_path():
            tools.append(("ffmpeg", FFMPEG_EXE))
        if not get_ffprobe_path():
            tools.append(("ffprobe", FFPROBE_EXE))
        if not tools:
            self._update_progress(1, 1, "Using system FFMPEG")
            return True, None

        BIN_DIR.mkdir(exist_ok=True)
        temp_zip = None
        part_path = None
        try:
            for idx, (tool_name, target_path) in enumerate(tools):
                url = f"{MACOS_FFMPEG_BASE_URL}/{arch}/release/{tool_name}.zip"
                temp_zip = BIN_DIR / f"{tool_name}_temp.zip"
                part_path = BIN_DIR / f".{tool_name}.part"
                self._update_progress(0, 0, f"Downloading {tool_name} ({idx + 1}/{len(tools)})...")
                response = requests.get(url, stream=True, timeout=30)
                response.raise_for_status()
                total_size = int(response.headers.get("content-length", 0))
                downloaded = 0
                with open(temp_zip, "wb") as f:
                    for chunk in response.iter_content(chunk_size=32768):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            self._update_progress(downloaded, total_size, f"Downloading {tool_name}...")

                self._update_progress(0, 1, f"Extracting {tool_name}...")
                extracted = False
                with zipfile.ZipFile(temp_zip, "r") as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        if Path(info.filename).name == tool_name:
                            with zf.open(info) as src, open(part_path, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            extracted = True
                            break
                temp_zip.unlink(missing_ok=True)
                temp_zip = None
                if not extracted or not part_path.exists() or part_path.stat().st_size == 0:
                    return False, f"Failed to extract {tool_name} binary."
                os.chmod(part_path, 0o755)
                if shutil.which("codesign"):
                    subprocess.run(
                        ["codesign", "--force", "--sign", "-", str(part_path)],
                        capture_output=True,
                        timeout=30,
                    )
                os.replace(part_path, target_path)
                part_path = None

            if not self.check_installed():
                return False, "FFmpeg binaries not found after installation."
            self._update_progress(1, 1, "Installation complete!")
            return True, None
        except requests.exceptions.RequestException as e:
            return False, f"Download failed: {str(e)}"
        except zipfile.BadZipFile:
            return False, "Downloaded FFmpeg archive is corrupted"
        except Exception as e:
            return False, f"Installation error: {str(e)}"
        finally:
            if temp_zip is not None:
                temp_zip.unlink(missing_ok=True)
            if part_path is not None:
                part_path.unlink(missing_ok=True)
    
    def _update_progress(self, current: int, total: int, message: str):
        """Internal helper to call progress callback"""
        if self.progress_callback:
            try:
                self.progress_callback(current, total, message)
            except Exception as e:
                print(f"Progress callback error: {e}")

def _make_executable(path: Path):
    if not IS_WINDOWS:
        if path.exists():
            if not os.access(path, os.X_OK):
                try:
                    os.chmod(path, 0o755)
                except Exception:
                    pass

def _resolve(bundled: Path, name: str) -> Optional[str]:
    _make_executable(bundled)
    
    if bundled.exists():
        if IS_WINDOWS or os.access(bundled, os.X_OK):
            return str(bundled)
    
    sys_path = shutil.which(name)
    if sys_path:
        return sys_path
        
    fallback_paths = []
    if sys.platform == "darwin":
        fallback_paths = [
            f"/opt/homebrew/bin/{name}",
            f"/usr/local/bin/{name}",
            f"/usr/bin/{name}"
        ]
    elif sys.platform.startswith("linux"):
        fallback_paths = [
            f"/usr/bin/{name}",
            f"/usr/local/bin/{name}",
            f"/snap/bin/{name}"
        ]
        
    for p in fallback_paths:
        if os.path.exists(p):
            if os.access(p, os.X_OK):
                return p
    return None

def get_ffmpeg_path() -> Optional[str]:
    return _resolve(FFMPEG_EXE, "ffmpeg")

def get_ffprobe_path() -> Optional[str]:
    return _resolve(FFPROBE_EXE, "ffprobe")
