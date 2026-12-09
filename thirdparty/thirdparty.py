import os
import platform
import sys
import argparse
import shutil
import subprocess
import json
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum, auto
from urllib.request import Request, urlopen
from zipfile import ZipFile
import tarfile
from typing import List, BinaryIO

# -------------------------------------------------------------------------
# Script made to download and build thirdparty dependencies
# -------------------------------------------------------------------------

PRINT_LOCK = threading.Lock()
SEVENZIP_LOCK = threading.Lock()


# Win32 Console Color Printing

_win32_legacy_con = False
_win32_handle = None

if os.name == "nt":
    if platform.release().startswith("10"):
        # hack to enter virtual terminal mode,
        # could do it properly, but that's a lot of lines and this works just fine
        subprocess.call('', shell=True)
    else:
        import ctypes

        _win32_handle = ctypes.windll.kernel32.GetStdHandle(-11)
        _win32_legacy_con = True


class Color(Enum):
    if _win32_legacy_con:
        RED = "4"
        DGREEN = "2"
        GREEN = "10"
        YELLOW = "6"
        BLUE = "1"
        MAGENTA = "13"
        CYAN = "3"  # or 9

        DEFAULT = "7"
    else:  # ansi escape chars
        RED = "\033[0;31m"
        DGREEN = "\033[0;32m"
        GREEN = "\033[1;32m"
        YELLOW = "\033[0;33m"
        BLUE = "\033[0;34m"
        MAGENTA = "\033[1;35m"
        CYAN = "\033[0;36m"

        DEFAULT = "\033[0m"


class Severity(Enum):
    WARNING = Color.YELLOW
    ERROR = Color.RED


WARNING_COUNT = 0


def warning(*text):
    _print_severity(Severity.WARNING, "\n          ", *text)
    global WARNING_COUNT
    WARNING_COUNT += 1


def error(*text):
    _print_severity(Severity.ERROR, "\n        ", *text, "\n")
    sys.exit(1)


def verbose(*text):
    print("".join(text))


def verbose_color(color: Color, *text):
    print_color(color, "".join(text))


def _print_severity(level: Severity, spacing: str, *text):
    print_color(level.value, f"[{level.name}] {spacing.join(text)}")


def win32_set_fore_color(color: int):
    ctypes.windll.kernel32.SetConsoleTextAttribute(_win32_handle, color)


def stdout_color(color: Color, *text):
    with PRINT_LOCK:
        if _win32_legacy_con:
            win32_set_fore_color(int(color.value))
            sys.stdout.write("".join(text))
            win32_set_fore_color(int(Color.DEFAULT.value))
        else:
            sys.stdout.write(color.value + "".join(text) + Color.DEFAULT.value)
        sys.stdout.flush()


def print_color(color: Color, *text):
    stdout_color(color, *text, "\n")


def set_con_color(color: Color):
    with PRINT_LOCK:
        if _win32_legacy_con:
            win32_set_fore_color(int(color.value))
        else:
            sys.stdout.write(color.value)


# TODO: make enum flags or something later on if you add another platform here
class OS(Enum):
    Any = auto(),
    Windows = auto(),
    Linux = auto(),


PUBLIC_DIR = "../public"
BUILD_DIR = "build"

if sys.platform in {"linux", "linux2"}:
    SYS_OS = OS.Linux
elif sys.platform == "win32":
    SYS_OS = OS.Windows
else:
    SYS_OS = None
    print("Error: unsupported/untested platform: " + sys.platform)
    sys.exit(1)


if SYS_OS == OS.Windows:
    DLL_EXT = ".dll"
    EXE_EXT = ".exe"
    LIB_EXT = ".lib"
elif SYS_OS == OS.Linux:
    DLL_EXT = ".so"
    EXE_EXT = ""
    LIB_EXT = ".a"


VS_PATH = ""
VS_DEVENV = ""
VS_MSBUILD = ""
VS_MSVC = "v143"


ERROR_LIST = []
CUR_PROJECT = "PROJECT"
ROOT_DIR = os.path.dirname(os.path.realpath(__file__))
DIR_STACK = []
BUILD_CONFIGS = ["Release"]


def record_error(msg: str):
    if not msg.endswith("\n"):
        msg += "\n"
    with PRINT_LOCK:
        ERROR_LIST.append(msg)
        sys.stderr.write(msg)
        sys.stderr.flush()


def set_project(name: str):
    global CUR_PROJECT
    CUR_PROJECT = name
    print(f"\n"
          f"---------------------------------------------------------\n"
          f" Current Project: {name}\n"
          f"---------------------------------------------------------\n")


def push_dir(path: str):
    abs_dir = os.path.abspath(path)
    DIR_STACK.append(abs_dir)
    os.chdir(abs_dir)


def pop_dir():
    if len(DIR_STACK) == 0:
        print("ERROR: DIRECTORY STACK IS EMPTY!")
        return

    abs_dir = DIR_STACK.pop()
    os.chdir(abs_dir)


def reset_dir():
    os.chdir(ROOT_DIR)


# System Command Failed!
def syscmd_err(ret: int, string: str, project: str = None):
    proj = project if project else CUR_PROJECT
    record_error(f"{proj}: {string}: return code {ret}")


def syscmd(cmd: str, string: str, project: str = None) -> bool:
    ret = os.system(cmd)
    if ret == 0:
        return True

    syscmd_err(ret, string, project)
    return False


def syscall(cmd: list, string: str, project: str = None) -> bool:
    ret = subprocess.call(cmd)
    if ret == 0:
        return True

    syscmd_err(ret, string, project)
    return False


def setup_vs_env():
    if ARGS.no_build:
        return

    vswhere_exe = os.path.join(ROOT_DIR, "vswhere.exe")
    if not os.path.isfile(vswhere_exe):
        record_error("vswhere: vswhere.exe not found")
        return

    global VS_PATH
    global VS_DEVENV
    global VS_MSBUILD

    vswhere = subprocess.Popen(
        [vswhere_exe, "-latest"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    for line in vswhere.stdout:
        if line.startswith("productPath"):
            VS_DEVENV = line[len("productPath: "):].strip()
            print(f"Set VS_DEVENV to \"{VS_DEVENV}\"")

        elif line.startswith("installationPath"):
            VS_PATH = line[len("installationPath: "):].strip()
            print(f"Set VS_PATH to \"{VS_PATH}\"")

    vswhere.wait()

    if VS_PATH == "" or VS_DEVENV == "":
        print("FATAL ERROR: Failed to find VS_DEVENV or VS_PATH?")
        sys.exit(3)

    VS_MSBUILD = os.path.join(VS_PATH, "Msbuild", "Current", "Bin", "amd64", "msbuild.exe")


def parse_args() -> argparse.Namespace:
    args = argparse.ArgumentParser(description="Download and build thirdparty dependencies for foto_falcon")
    args.add_argument("-nb", "--no-build", action="store_true", help="Only download/extract libraries, don't build them")
    args.add_argument("-t", "--target", nargs="+", help="Only download and build specific libraries")
    args.add_argument(
        "--configs",
        nargs="+",
        default=["Release"],
        choices=["Release", "Debug", "RelWithDebInfo"],
        help="CMake build configurations to compile (default: Release)",
    )
    args.add_argument(
        "--all-configs",
        action="store_true",
        help="Build Release, Debug, and RelWithDebInfo configurations",
    )
    args.add_argument("-f", "--force", action="store_true", help="Force re-download and re-extract everything")
    args.add_argument("-c", "--clean", action="store_true", help="Clean build folders inside thirdparty libraries")
    return args.parse_args()


# =================================================================================================


def cmake_built_targets(targets: List[str]):
    global CUR_PROJECT
    for target in targets:
        print(f"Building {CUR_PROJECT} - {target}\n")
        if not syscmd(f"cmake --build ./build --config {target} --parallel", f"Failed to build in {target}"):
            return False

    return True


def active_configs(supported: List[str]) -> List[str]:
    selected = [cfg for cfg in BUILD_CONFIGS if cfg in supported]
    return selected if selected else [supported[0]]


# =================================================================================================


def post_jpeg_extract():
    if ARGS.no_build or not os.path.isdir("libjpeg-turbo"):
        return

    set_project("libjpeg-turbo")
    os.chdir("libjpeg-turbo")

    build_options = "-DWITH_TOOLS=OFF -DWITH_TESTS=OFF -DWITH_SYSTEM_SPNG=OFF -DWITH_SYSTEM_ZLIB=OFF -DPNG_SUPPORTED=OFF"

    if not syscmd(f"cmake -B build {build_options} .", "Failed to run cmake"):
        return

    cmake_built_targets(active_configs(["Release", "Debug"]))


# =================================================================================================


def post_zlib_extract():
    if ARGS.no_build or not os.path.isdir("zlib-ng"):
        return

    set_project("zlib-ng")
    os.chdir("zlib-ng")

    build_options = "-DWITH_GTEST=OFF -DZLIB_COMPAT=ON"

    if not syscmd(f"cmake -B build {build_options} .", "Failed to run cmake"):
        return

    # libspng links against Release/zlibstatic.lib on Windows, so keep Release built when needed
    targets = active_configs(["Release", "Debug"])
    if SYS_OS == OS.Windows and "Release" not in targets:
        targets = ["Release"] + targets

    cmake_built_targets(targets)


# =================================================================================================


def post_libspng_extract():
    if ARGS.no_build or not os.path.isdir("libspng"):
        return

    set_project("libspng")
    os.chdir("libspng")

    zlib_path = os.path.join(ROOT_DIR, "zlib-ng", "build")
    if SYS_OS == OS.Windows:
        zlib_build = os.path.join(zlib_path, "Release", "zlibstatic.lib")
    else:
        zlib_build = os.path.join(zlib_path, "libz.so")

    build_options = f'-DBUILD_EXAMPLES=OFF -DSPNG_SHARED=ON "-DZLIB_LIBRARY={zlib_build}" "-DZLIB_INCLUDE_DIR={zlib_path}"'

    if not syscmd(f"cmake -B build {build_options} .", "Failed to run cmake"):
        return

    cmake_built_targets(["Release"])


# =================================================================================================


def post_libwebp_extract():
    if ARGS.no_build or not os.path.isdir("libwebp"):
        return

    set_project("libwebp")
    os.chdir("libwebp")

    build_options = (
        "-DWEBP_BUILD_ANIM_UTILS=OFF "
        "-DWEBP_BUILD_CWEBP=OFF "
        "-DWEBP_BUILD_DWEBP=OFF "
        "-DWEBP_BUILD_GIF2WEBP=OFF "
        "-DWEBP_BUILD_IMG2WEBP=OFF "
        "-DWEBP_BUILD_VWEBP=ON "
        "-DWEBP_BUILD_EXTRAS=OFF "
    )

    if not syscmd(f"cmake -B build {build_options} .", "Failed to run cmake"):
        return

    cmake_built_targets(active_configs(["RelWithDebInfo", "Release", "Debug"]))


# =================================================================================================


def post_freetype_extract():
    if ARGS.no_build or not os.path.isdir("freetype"):
        return

    set_project("Freetype")
    os.chdir("freetype")

    if SYS_OS == OS.Windows:
        if not VS_MSBUILD:
            setup_vs_env()

        # CMakeLists.txt links against objs/x64/Release Static
        ft_configs = []
        if "Release" in BUILD_CONFIGS or "RelWithDebInfo" in BUILD_CONFIGS:
            ft_configs.append("Release Static")
        if "Debug" in BUILD_CONFIGS:
            ft_configs.append("Debug Static")
        if not ft_configs:
            ft_configs = ["Release Static"]

        for cfg in ft_configs:
            print(f"Building Freetype - {cfg}\n")
            cmd = [
                VS_MSBUILD,
                "builds\\windows\\vc2010\\freetype.vcxproj",
                f"-property:Configuration={cfg}",
                "-property:Platform=x64",
            ]
            syscall(cmd, f"Failed to build Freetype ({cfg})")
    else:
        print("Skipping Freetype build on Linux (system freetype package is used)")


# =================================================================================================


def compile_nativefiledialog():
    if ARGS.no_build or not os.path.isdir("nativefiledialog"):
        return

    set_project("Native File Dialog")
    os.chdir("nativefiledialog")

    if not syscmd("cmake -B build .", "Failed to run cmake"):
        return

    cmake_built_targets(active_configs(["RelWithDebInfo", "Release", "Debug"]))


# =================================================================================================


def compile_ckdl():
    if ARGS.no_build or not os.path.isdir("ckdl"):
        return

    set_project("ckdl")
    os.chdir("ckdl")

    if not syscmd("cmake -B build -DBUILD_SHARED_LIBS=ON .", "Failed to run cmake"):
        return

    cmake_built_targets(active_configs(["RelWithDebInfo", "Release", "Debug"]))


# =================================================================================================


def libjxl_fetch():
    # Stable version of libjxl to use
    branch = "v0.12.x"
    jxl_dir = os.path.join(ROOT_DIR, "libjxl")
    version_file = os.path.join(jxl_dir, "IMAGE_VIEW_VERSION")

    redownload = ARGS.force
    if not redownload and os.path.isdir(jxl_dir):
        if os.path.isfile(version_file):
            with open(version_file, "r") as version_io:
                version = version_io.read().strip()

            if version != branch:
                print_color(Color.YELLOW, f"JXL: Version mismatch: got version {version}, expected {branch}")
                redownload = True
        else:
            print_color(Color.YELLOW, "JXL: Version file not found, redownloading!")
            redownload = True

    if redownload and os.path.isdir(jxl_dir):
        shutil.rmtree(jxl_dir)

    if not os.path.isdir(jxl_dir):
        print_color(Color.CYAN, f"Cloning \"jxl\" ({branch})")
        if not syscall(
            ["git", "clone", "--branch", branch, "--single-branch", "--depth", "1", "https://github.com/libjxl/libjxl.git", jxl_dir],
            "Failed to clone libjxl with git",
            project="jxl",
        ):
            return

        if not syscall(
            ["git", "-C", os.path.join(jxl_dir, "third_party"), "submodule", "update", "--depth", "1", "--init", "highway", "brotli", "skcms", "libpng", "zlib"],
            "Failed to init libjxl submodules",
            project="jxl",
        ):
            return

        with open(version_file, "w") as version_io:
            version_io.write(branch)
    else:
        print_color(Color.CYAN, "Already Downloaded: jxl")


def libjxl_build():
    if ARGS.no_build or not os.path.isdir("libjxl"):
        return

    set_project("jxl")
    os.chdir("libjxl")

    defines = (
        "-DBUILD_SHARED_LIBS=ON "
        "-DJPEGXL_ENABLE_FUZZERS=OFF "
        "-DCXX_FUZZERS_SUPPORTED=OFF "
        "-DJPEGXL_ENABLE_DOXYGEN=OFF "
        "-DJPEGXL_ENABLE_MANPAGES=OFF "
        "-DJPEGXL_ENABLE_EXAMPLES=OFF "
        "-DJPEGXL_ENABLE_JNI=OFF "
        "-DJPEGXL_ENABLE_OPENEXR=OFF "
        "-DJPEGXL_ENABLE_SJPEG=OFF "
        "-DJPEGXL_ENABLE_BENCHMARK=OFF "
        "-DBUILD_TESTING=OFF "
        "-DJPEGXL_ENABLE_TOOLS=OFF"
    )

    if not syscmd(f"cmake -B build -DCMAKE_BUILD_TYPE=Release {defines}", "Failed to run cmake"):
        return

    cmake_built_targets(["Release"])


# =================================================================================================


def compile_sourcepp():
    if ARGS.no_build or not os.path.isdir("sourcepp"):
        return

    set_project("sourcepp")
    os.chdir("sourcepp")

    build_ops = (
        "-DSOURCEPP_LIBS_START_ENABLED=OFF "
        "-DSOURCEPP_USE_VTFPP=ON "
        "-DSOURCEPP_VTFPP_SUPPORT_EXR=OFF "
        "-DSOURCEPP_VTFPP_SUPPORT_JXL=OFF "
        "-DSOURCEPP_VTFPP_SUPPORT_QOI=OFF "
        "-DSOURCEPP_VTFPP_SUPPORT_WEBP=OFF "
    )

    if not syscmd(f"cmake -B build {build_ops} .", "Failed to run cmake"):
        return

    cmake_built_targets(active_configs(["RelWithDebInfo", "Release", "Debug"]))


# =================================================================================================


def get_latest_mpv_release():
    api_url = "https://api.github.com/repos/shinchiro/mpv-winbuild-cmake/releases/latest"
    req = Request(api_url, headers={'User-Agent': 'Mozilla/5.0'})

    try:
        response = urlopen(req, timeout=30)
        data = json.loads(response.read().decode('utf-8'))

        for asset in data.get('assets', []):
            name = asset.get('name', '')
            if name.startswith('mpv-dev-x86_64-v3-'):
                return asset.get('browser_download_url'), name

    except Exception as e:
        record_error(f"mpv: Error fetching latest release from GitHub API: {e}")

    return None, None


# =================================================================================================

'''
Basic Structure for a task here:
{
    # Task Name: Doubles as the folder name and the "package/task" name in this script, so you can skip it or only use it, etc.
    "name": "ENTRY",

    # OPTIONAL: URL for downloading the file
    "url":  "ENTRY",

    # OPTIONAL: Callable returning (url, filename) lazily only when download is actually needed
    "url_func": function_pointer,

    # OPTIONAL: Filename that gets downloaded, most stuff from github is different from the url filename
    "file": "FILENAME.zip/7z",

    # OPTIONAL: Custom fetch function to run during Phase 1 (e.g. git clone)
    "fetch_func": function_pointer,

    # OPTIONAL: A compile/setup function to run during Phase 2 after extracting it
    "func": function_pointer,

    # OPTIONAL: Name of the folder the file is extracted to, and will be renamed to what "name" is, usually not needed
    "extracted_folder": "",

    # OPTIONAL: Name of the folder to extract into
    "extract_folder": "",

    # OPTIONAL: If we can't extract this, tell the user to extract it manually
    "user_extract": False,
},
'''


TASK_LIST = {
    # All Platforms
    OS.Any: [
        {
            "name": "freetype",
            "url":  "https://nongnu.askapache.com/freetype/freetype-2.14.1.tar.xz",
            "file": "freetype-2.14.1.tar.xz",
            "func": post_freetype_extract,
        },
        {
            "name": "libjpeg-turbo",
            "url":  "https://github.com/libjpeg-turbo/libjpeg-turbo/archive/refs/tags/3.2.0.zip",
            "file": "libjpeg-turbo-3.2.0.zip",
            "func": post_jpeg_extract,
        },
        {
            "name": "zlib-ng",
            "url":  "https://github.com/zlib-ng/zlib-ng/archive/refs/tags/2.2.5.zip",
            "file": "zlib-ng-2.2.5.zip",
            "func": post_zlib_extract,
        },
        {
            "name": "libspng",
            "url":  "https://github.com/felixbuenemann/libspng/archive/refs/heads/apng-support.zip",
            "file": "libspng-apng-support.zip",
            "func": post_libspng_extract,
        },
        {
            "name": "libwebp",
            "url":  "https://github.com/webmproject/libwebp/archive/refs/heads/main.zip",
            "file": "libwebp-main.zip",
            "func": post_libwebp_extract,
        },
        {
            "name": "ckdl",
            "url":  "https://github.com/tjol/ckdl/archive/refs/heads/main.zip",
            "file": "ckdl-main.zip",
            "func": compile_ckdl,
        },
        {
            "name": "glm",
            "url":  "https://github.com/g-truc/glm/releases/download/1.0.3/glm-1.0.3.zip",
            "file": "glm-1.0.3.zip",
            "extracted_folder": "glm",
        },
        {
            "name": "jxl",
            "fetch_func": libjxl_fetch,
            "func": libjxl_build,
        },
        {
            "name": "sourcepp",
            "url":  "https://github.com/craftablescience/sourcepp/archive/refs/tags/v2026.11.1.zip",
            "file": "sourcepp-2026.11.1.zip",
            "func": compile_sourcepp,
        },
    ],

    # Windows Only
    OS.Windows: [
        # MUST BE FIRST FOR VSWHERE !!!!!
        {
            "name": "vswhere",
            "url":  "https://github.com/microsoft/vswhere/releases/download/2.8.4/vswhere.exe",
            "file": "vswhere.exe",
            "func": setup_vs_env,
        },
        {
            "name": "SDL3",
            "url":  "https://github.com/libsdl-org/SDL/releases/download/release-3.2.24/SDL3-devel-3.2.24-VC.zip",
            "file": "SDL3-3.2.24.zip",
        },
        {
            "name": "FreeImageRe",
            "url":  "https://github.com/agruzdev/FreeImageRe/releases/download/v4.2.0/FreeImageRe-v4.2.0-win64.zip",
            "extract_folder": "FreeImageRe",
            "file": "FreeImageRe-v4.2.0-win64.zip",
        },
        {
            "name": "mpv",
            "url_func": get_latest_mpv_release,
            "extract_folder": "mpv",
        },
        {
            "name": "ffmpeg",
            "url":  "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-lgpl-shared.zip",
            "file": "ffmpeg-master-latest-win64-lgpl-shared.zip",
        },
    ],

    # Linux Only
    OS.Linux: [
        {
            "name": "FreeImageRe",
            "url":  "https://github.com/agruzdev/FreeImageRe/releases/download/v4.1.1/FreeImageRe-v4.1.1-linux64.zip",
            "extract_folder": "FreeImageRe",
            "file": "FreeImageRe-v4.1.1-linux64.zip",
        },
    ],
}


# =================================================================================================


def download_file(url: str, project: str = "download") -> bytes:
    req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        response = urlopen(req, timeout=120)
        file_data: bytes = response.read()
    except Exception as exc:
        record_error(f"{project}: Error opening url {url}: {exc}")
        return b""

    return file_data


def write_file(file: str, file_data: bytes, project: str = "write") -> bool:
    try:
        file_io: BinaryIO
        with open(file, mode="wb") as file_io:
            file_io.write(file_data)
    except Exception as exc:
        record_error(f"{project}: Failed to write \"{file}\": {exc}")
        return False

    return True


def get_7z():
    if SYS_OS == OS.Windows:
        for exe in ("7z.exe", "7z"):
            path_7z = shutil.which(exe)
            if path_7z:
                return path_7z

        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\7-Zip") as key:
                install_location, _ = winreg.QueryValueEx(key, "InstallLocation")
                path_7z = os.path.join(install_location, "7z.exe")
                if os.path.exists(path_7z):
                    return path_7z
        except Exception:
            pass

        fallback7z = os.path.join(ROOT_DIR, "7z", "7zr.exe")
        if os.path.exists(fallback7z):
            return fallback7z
    else:
        for exe in ("7z", "7zz", "7za"):
            path_7z = shutil.which(exe)
            if path_7z:
                return path_7z

    return None


def check_7z(project: str = "7z"):
    with SEVENZIP_LOCK:
        path_7z = get_7z()
        if path_7z:
            return path_7z

        if SYS_OS == OS.Windows:
            fallback7z = os.path.join(ROOT_DIR, "7z", "7zr.exe")
            os.makedirs(os.path.dirname(fallback7z), exist_ok=True)
            print_color(Color.GREEN, "Downloading 7zr.exe")

            file_data = download_file("https://www.7-zip.org/a/7zr.exe", project="7zr")
            if file_data != b"" and write_file(fallback7z, file_data, project="7zr"):
                return fallback7z

            record_error(f"{project}: Failed to download 7zr.exe")
            return None

        record_error(f"{project}: 7z not found on PATH (install p7zip / 7zip)")
        return None


def extract_file_user(file: str, folder: str) -> bool:
    # play bell/error sound
    print("\007")

    print(f"Please extract the file \"{file}\" into a folder named \"{folder}\" yourself, current libraries don't support extracting it")
    input("Press Enter when finished")

    if not os.path.exists(folder):
        print("Extracted folder does not exist? Skipping")
        return False

    return True


def extract_file(tmp_file: str, file_ext: str, tmp_folder: str, folder: str, user_extract: bool, project: str) -> bool:
    if not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)

    return_value = False
    if user_extract:
        return_value = extract_file_user(tmp_file, tmp_folder)
    else:
        if file_ext == "7z":
            path_7z = check_7z(project)
            if path_7z:
                return_value = syscall([path_7z, "x", tmp_file, f"-o{folder}", "-y"], "Failed to extract 7z archive", project=project)
        elif file_ext == "xz":
            with tarfile.open(tmp_file, "r:xz") as tar:
                tar.extractall(path=folder)
            return_value = True
        elif file_ext == "gz":
            if tmp_file.endswith(".tar.gz"):
                with tarfile.open(tmp_file, "r:gz") as tar:
                    tar.extractall(path=folder)
                return_value = True
        elif file_ext == "zip":
            with ZipFile(tmp_file) as zf:
                zf.extractall(folder)
            return_value = True
        elif file_ext == "exe":
            return_value = True
        else:
            return_value = extract_file_user(tmp_file, tmp_folder)

    if return_value and file_ext != "exe" and os.path.exists(tmp_file):
        os.remove(tmp_file)

    return return_value


def fetch_item(item: dict):
    name = item.get("name", "")
    if ARGS.target is not None and name not in ARGS.target:
        return

    # 1. Custom fetch functions (like git clone for libjxl)
    fetch_func = item.get("fetch_func")
    if fetch_func:
        try:
            fetch_func()
        except Exception as exc:
            record_error(f"{name}: Fetch function crashed: {exc}")
        return

    # 2. Standard URL / archive download
    url = item.get("url", "")
    file = item.get("file", "")
    url_func = item.get("url_func")
    extract_folder = item.get("extract_folder", ".")
    user_extract = item.get("user_extract", False)

    if not file and not url_func:
        return

    # Check if already downloaded BEFORE making any GitHub API call
    target_dir = os.path.join(ROOT_DIR, name)
    is_non_archive = bool(file) and file.rsplit(".", 1)[-1] not in ("zip", "7z", "xz", "gz")
    already_present = os.path.isfile(os.path.join(ROOT_DIR, file)) if is_non_archive else os.path.isdir(target_dir)

    if already_present and not ARGS.force:
        print_color(Color.CYAN, f"Already Downloaded: {name}")
        return

    if url_func:
        resolved_url, resolved_file = url_func()
        if not resolved_url or not resolved_file:
            record_error(f"{name}: Failed to resolve download URL")
            return
        url = resolved_url
        file = resolved_file

    folder, file_ext = file.rsplit(".", 1)
    is_zip = file_ext in ("zip", "7z", "xz", "gz")

    if not url:
        record_error(f"{name}: Download file specified, but no url to download it!")
        return

    if folder.endswith(".tar"):
        folder = folder.rsplit(".", 1)[0]

    extracted_folder = item.get("extracted_folder")
    if extracted_folder:
        folder = extracted_folder

    print_color(Color.CYAN, f"Downloading \"{name}\"")
    file_data: bytes = download_file(url, project=name)
    if file_data == b"":
        return

    tmp_file = os.path.join(ROOT_DIR, file if (user_extract or not is_zip) else "tmp." + file)
    if not write_file(tmp_file, file_data, project=name):
        return

    # Defer interactive user extraction to main thread during Phase 2
    if is_zip and not user_extract:
        dest_folder = ROOT_DIR if extract_folder == "." else os.path.join(ROOT_DIR, extract_folder)
        if ARGS.force and extract_folder != "." and os.path.isdir(dest_folder):
            shutil.rmtree(dest_folder)

        if not extract_file(tmp_file, file_ext, folder, dest_folder, False, project=name):
            return

        if folder != name and extract_folder == ".":
            src_path = os.path.join(ROOT_DIR, folder)
            if os.path.isdir(target_dir):
                shutil.rmtree(target_dir)
            if os.path.exists(src_path):
                os.rename(src_path, target_dir)


def build_item(item: dict):
    name = item.get("name", "")
    if ARGS.target is not None and name not in ARGS.target:
        return

    # Handle any deferred interactive extraction on the main thread
    if item.get("user_extract", False):
        file = item.get("file", "")
        if file:
            folder = item.get("extracted_folder", file.rsplit(".", 1)[0])
            file_path = os.path.join(ROOT_DIR, file)
            if os.path.exists(file_path):
                if extract_file_user(file_path, os.path.join(ROOT_DIR, folder)):
                    os.remove(file_path)

    func = item.get("func")
    if func:
        print_color(Color.CYAN, f"Running Task Function: \"{name}\"")
        try:
            func()
        except Exception as exc:
            record_error(f"{name}: Task function crashed: {exc}")
        finally:
            reset_dir()


def clean_builds():
    all_tasks = TASK_LIST[SYS_OS] + TASK_LIST[OS.Any]
    cleaned = 0
    for item in all_tasks:
        name = item.get("name", "")
        if ARGS.target is not None and name not in ARGS.target:
            continue

        folder_name = "libjxl" if name == "jxl" else name
        build_path = os.path.join(ROOT_DIR, folder_name, "build")
        if os.path.isdir(build_path):
            print_color(Color.YELLOW, f"Cleaning {build_path}")
            shutil.rmtree(build_path)
            cleaned += 1

    print_color(Color.GREEN, f"Cleaned {cleaned} build folder(s)")


def main():
    global BUILD_CONFIGS
    reset_dir()

    if ARGS.all_configs:
        BUILD_CONFIGS = ["RelWithDebInfo", "Release", "Debug"]
    else:
        BUILD_CONFIGS = ARGS.configs

    if ARGS.clean:
        clean_builds()
        return

    active_tasks = TASK_LIST[SYS_OS] + TASK_LIST[OS.Any]

    print_color(Color.GREEN, "\n--- Phase 1: Downloading & Extracting ---\n")
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(fetch_item, item) for item in active_tasks]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                record_error(f"Worker thread failed: {exc}")

    print_color(Color.GREEN, f"\n--- Phase 2: Building ({', '.join(BUILD_CONFIGS)}) ---\n")

    # Run platform-specific tasks first (vswhere must run before builds on Windows)
    for item in TASK_LIST[SYS_OS]:
        build_item(item)

    for item in TASK_LIST[OS.Any]:
        build_item(item)

    errors_str = "Error" if len(ERROR_LIST) == 1 else "Errors"
    if len(ERROR_LIST) > 0:
        print("\n---------------------------------------------------------")
        sys.stderr.write(f"\n{len(ERROR_LIST)} {errors_str}:\n")
        for err in ERROR_LIST:
            sys.stderr.write(err)

    print(f"\n"
          f"---------------------------------------------------------\n"
          f" Finished - {len(ERROR_LIST)} {errors_str}\n"
          f"---------------------------------------------------------\n")

    if len(ERROR_LIST) > 0:
        sys.exit(1)


if __name__ == "__main__":
    ARGS = parse_args()
    main()
