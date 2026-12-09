import os
import re
import platform
import sys
import time
import queue
import argparse
import shutil
import subprocess
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from enum import Enum, auto
from urllib.request import Request, urlopen
from zipfile import ZipFile
import tarfile
from typing import Dict, List, Optional, Tuple, BinaryIO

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
CONFIGURED_PROJECTS = set()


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
    with PRINT_LOCK:
        print(f"\n"
              f"---------------------------------------------------------\n"
              f" Current Project: {name}\n"
              f"---------------------------------------------------------\n", flush=True)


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


def syscall(cmd: list, string: str, project: str = None, cwd: str = None, env: dict = None) -> bool:
    ret = subprocess.call(cmd, cwd=cwd, env=env)
    if ret == 0:
        return True

    syscmd_err(ret, string, project)
    return False


def make_build_env() -> dict:
    env = os.environ.copy()
    if SYS_OS == OS.Windows:
        # /MP compiles source files inside each vcxproj across all CPU cores; /FS keeps Debug PDB writes safe
        existing_cl = env.get("CL", "")
        extra_flags = []
        if "/MP" not in existing_cl:
            extra_flags.append("/MP")
        if "/FS" not in existing_cl:
            extra_flags.append("/FS")
        if extra_flags:
            env["CL"] = (existing_cl + " " + " ".join(extra_flags)).strip()
    return env


def setup_vs_env():
    global VS_PATH
    global VS_DEVENV
    global VS_MSBUILD

    if ARGS.no_build or VS_MSBUILD:
        return

    vswhere_exe = os.path.join(ROOT_DIR, "vswhere.exe")
    if not os.path.isfile(vswhere_exe):
        record_error("vswhere: vswhere.exe not found")
        return

    vswhere = subprocess.Popen(
        [vswhere_exe, "-latest"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    for line in vswhere.stdout:
        if line.startswith("productPath"):
            VS_DEVENV = line[len("productPath: "):].strip()
            print_color(Color.DEFAULT, f"Set VS_DEVENV to \"{VS_DEVENV}\"")

        elif line.startswith("installationPath"):
            VS_PATH = line[len("installationPath: "):].strip()
            print_color(Color.DEFAULT, f"Set VS_PATH to \"{VS_PATH}\"")

    vswhere.wait()

    if VS_PATH == "" or VS_DEVENV == "":
        record_error("vswhere: Failed to find VS_DEVENV or VS_PATH")
        return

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


def cmake_configure(project: str, folder: str, extra_args: List[str]) -> bool:
    src_dir = os.path.join(ROOT_DIR, folder)
    build_dir = os.path.join(src_dir, "build")
    if not os.path.isdir(src_dir):
        return False

    start = time.monotonic()
    print_color(Color.CYAN, f"Configuring \"{project}\"")
    cmd = ["cmake", "-S", src_dir, "-B", build_dir] + extra_args
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    elapsed = time.monotonic() - start

    if res.returncode != 0:
        with PRINT_LOCK:
            sys.stderr.write(f"\n--- CMake configure failed for {project} ---\n{res.stdout}\n")
        syscmd_err(res.returncode, "Failed to run cmake", project=project)
        return False

    print_color(Color.GREEN, f"Configured \"{project}\" ({elapsed:.1f}s)")
    with PRINT_LOCK:
        CONFIGURED_PROJECTS.add(project)
    return True


def cmake_build_targets(folder: str, configs: List[str], targets: Optional[List[str]] = None) -> bool:
    build_dir = os.path.join(ROOT_DIR, folder, "build")
    env = make_build_env()

    for cfg in configs:
        target_label = f" [{' '.join(targets)}]" if targets else ""
        print(f"Building {CUR_PROJECT} - {cfg}{target_label}\n", flush=True)
        cmd = ["cmake", "--build", build_dir, "--config", cfg, "--parallel"]
        if targets:
            cmd += ["--target"] + targets

        if not syscall(cmd, f"Failed to build in {cfg}", env=env):
            return False

    return True


def active_configs(supported: List[str]) -> List[str]:
    selected = [cfg for cfg in BUILD_CONFIGS if cfg in supported]
    return selected if selected else [supported[0]]


def files_exist(rel_paths: List[str]) -> bool:
    return all(os.path.isfile(os.path.join(ROOT_DIR, p)) for p in rel_paths)


def is_lib_built(name: str) -> bool:
    if ARGS.force:
        return False

    if name == "freetype":
        if SYS_OS != OS.Windows:
            return True
        ft_configs = []
        if "Release" in BUILD_CONFIGS or "RelWithDebInfo" in BUILD_CONFIGS:
            ft_configs.append("Release Static")
        if "Debug" in BUILD_CONFIGS:
            ft_configs.append("Debug Static")
        if not ft_configs:
            ft_configs = ["Release Static"]
        return files_exist([os.path.join("freetype", "objs", "x64", cfg, "freetype.lib") for cfg in ft_configs])

    if name == "libjpeg-turbo":
        if SYS_OS == OS.Windows:
            configs = active_configs(["Release", "Debug"])
            return files_exist([
                os.path.join("libjpeg-turbo", "build", cfg, f)
                for cfg in configs for f in ("turbojpeg.lib", "turbojpeg.dll")
            ])
        return files_exist([os.path.join("libjpeg-turbo", "build", "libturbojpeg.so")])

    if name == "zlib-ng":
        if SYS_OS == OS.Windows:
            configs = active_configs(["Release", "Debug"])
            if "Release" not in configs:
                configs = ["Release"] + configs
            return files_exist([os.path.join("zlib-ng", "build", cfg, "zlibstatic.lib") for cfg in configs])
        return files_exist([os.path.join("zlib-ng", "build", "libz.so")])

    if name == "libspng":
        if SYS_OS == OS.Windows:
            return files_exist([
                os.path.join("libspng", "build", "Release", "spng.lib"),
                os.path.join("libspng", "build", "Release", "spng.dll"),
            ])
        return files_exist([os.path.join("libspng", "build", "libspng.so")])

    if name == "libwebp":
        if SYS_OS == OS.Windows:
            configs = active_configs(["RelWithDebInfo", "Release", "Debug"])
            return files_exist([
                os.path.join("libwebp", "build", cfg, f)
                for cfg in configs for f in ("libwebpdecoder.lib", "libwebpdemux.lib")
            ])
        return files_exist([
            os.path.join("libwebp", "build", "libwebpdecoder.a"),
            os.path.join("libwebp", "build", "libwebpdemux.a"),
        ])

    if name == "ckdl":
        if SYS_OS == OS.Windows:
            configs = active_configs(["RelWithDebInfo", "Release", "Debug"])
            return files_exist([
                os.path.join("ckdl", "build", cfg, f)
                for cfg in configs for f in ("kdl.lib", "kdl.dll")
            ])
        return files_exist([os.path.join("ckdl", "build", "libkdl.so")])

    if name == "jxl":
        if SYS_OS == OS.Windows:
            return True
        return files_exist([
            os.path.join("libjxl", "build", "lib", "libjxl.so"),
            os.path.join("libjxl", "build", "lib", "libjxl_cms.so"),
            os.path.join("libjxl", "build", "lib", "libjxl_threads.so"),
        ])

    if name == "sourcepp":
        if SYS_OS == OS.Windows:
            configs = active_configs(["RelWithDebInfo", "Release", "Debug"])
            return files_exist([
                os.path.join("sourcepp", "build", cfg, f)
                for cfg in configs for f in ("sourcepp_vtfpp.lib", "sourcepp.lib", "sourcepp_compression.lib")
            ])
        return files_exist([os.path.join("sourcepp", "build", "libsourcepp_vtfpp.a")])

    return False


# =================================================================================================


def configure_jpeg():
    return cmake_configure(
        "libjpeg-turbo",
        "libjpeg-turbo",
        [
            "-DWITH_TOOLS=OFF",
            "-DWITH_TESTS=OFF",
            "-DWITH_SYSTEM_SPNG=OFF",
            "-DWITH_SYSTEM_ZLIB=OFF",
            "-DPNG_SUPPORTED=OFF",
            "-DENABLE_STATIC=OFF",
        ],
    )


def build_jpeg():
    if ARGS.no_build or "libjpeg-turbo" not in CONFIGURED_PROJECTS:
        return

    set_project("libjpeg-turbo")
    cmake_build_targets("libjpeg-turbo", active_configs(["Release", "Debug"]), targets=["turbojpeg"])


# =================================================================================================


def configure_zlib():
    return cmake_configure(
        "zlib-ng",
        "zlib-ng",
        [
            "-DWITH_GTEST=OFF",
            "-DZLIB_COMPAT=ON",
            "-DZLIB_ENABLE_TESTS=OFF",
        ],
    )


def build_zlib():
    if ARGS.no_build or "zlib-ng" not in CONFIGURED_PROJECTS:
        return

    set_project("zlib-ng")
    # libspng links against Release/zlibstatic.lib on Windows, so keep Release built when needed
    configs = active_configs(["Release", "Debug"])
    if SYS_OS == OS.Windows and "Release" not in configs:
        configs = ["Release"] + configs

    target = ["zlibstatic"] if SYS_OS == OS.Windows else ["zlib"]
    cmake_build_targets("zlib-ng", configs, targets=target)


# =================================================================================================


def build_libspng():
    if ARGS.no_build or not os.path.isdir(os.path.join(ROOT_DIR, "libspng")):
        return

    set_project("libspng")

    # libspng depends on zlib-ng/build output, so configure it right after zlib-ng builds
    zlib_path = os.path.join(ROOT_DIR, "zlib-ng", "build")
    if SYS_OS == OS.Windows:
        zlib_build = os.path.join(zlib_path, "Release", "zlibstatic.lib")
    else:
        zlib_build = os.path.join(zlib_path, "libz.so")

    if not cmake_configure(
        "libspng",
        "libspng",
        [
            "-DBUILD_EXAMPLES=OFF",
            "-DSPNG_SHARED=ON",
            f"-DZLIB_LIBRARY={zlib_build}",
            f"-DZLIB_INCLUDE_DIR={zlib_path}",
        ],
    ):
        return

    cmake_build_targets("libspng", ["Release"], targets=["spng"])


# =================================================================================================


def configure_libwebp():
    return cmake_configure(
        "libwebp",
        "libwebp",
        [
            "-DWEBP_BUILD_ANIM_UTILS=OFF",
            "-DWEBP_BUILD_CWEBP=OFF",
            "-DWEBP_BUILD_DWEBP=OFF",
            "-DWEBP_BUILD_GIF2WEBP=OFF",
            "-DWEBP_BUILD_IMG2WEBP=OFF",
            "-DWEBP_BUILD_VWEBP=OFF",
            "-DWEBP_BUILD_EXTRAS=OFF",
        ],
    )


def build_libwebp():
    if ARGS.no_build or "libwebp" not in CONFIGURED_PROJECTS:
        return

    set_project("libwebp")
    cmake_build_targets(
        "libwebp",
        active_configs(["RelWithDebInfo", "Release", "Debug"]),
        targets=["webpdecoder", "webpdemux"],
    )


# =================================================================================================


def build_freetype():
    ft_dir = os.path.join(ROOT_DIR, "freetype")
    if ARGS.no_build or not os.path.isdir(ft_dir):
        return

    set_project("Freetype")

    if SYS_OS == OS.Windows:
        if not VS_MSBUILD:
            setup_vs_env()
        if not VS_MSBUILD:
            return

        # CMakeLists.txt links against objs/x64/Release Static
        ft_configs = []
        if "Release" in BUILD_CONFIGS or "RelWithDebInfo" in BUILD_CONFIGS:
            ft_configs.append("Release Static")
        if "Debug" in BUILD_CONFIGS:
            ft_configs.append("Debug Static")
        if not ft_configs:
            ft_configs = ["Release Static"]

        env = make_build_env()
        for cfg in ft_configs:
            print(f"Building Freetype - {cfg}\n", flush=True)
            cmd = [
                VS_MSBUILD,
                "builds\\windows\\vc2010\\freetype.vcxproj",
                "-m",
                f"-property:Configuration={cfg}",
                "-property:Platform=x64",
            ]
            syscall(cmd, f"Failed to build Freetype ({cfg})", cwd=ft_dir, env=env)
    else:
        print("Skipping Freetype build on Linux (system freetype package is used)")


# =================================================================================================


def configure_ckdl():
    return cmake_configure(
        "ckdl",
        "ckdl",
        [
            "-DBUILD_SHARED_LIBS=ON",
            "-DBUILD_TESTING=OFF",
        ],
    )


def build_ckdl():
    if ARGS.no_build or "ckdl" not in CONFIGURED_PROJECTS:
        return

    set_project("ckdl")
    cmake_build_targets("ckdl", active_configs(["RelWithDebInfo", "Release", "Debug"]), targets=["kdl"])


# =================================================================================================


def libjxl_fetch():
    jxl_dir = os.path.join(ROOT_DIR, "libjxl")
    version_file = os.path.join(jxl_dir, "IMAGE_VIEW_VERSION")

    if SYS_OS == OS.Windows:
        # Use official prebuilt Windows binaries instead of compiling 187 Highway SIMD files from source
        prebuilt_ver = "v0.12.0-prebuilt"
        prebuilt_url = "https://github.com/libjxl/libjxl/releases/download/v0.12.0/jxl-x64-windows.7z"
        expected_dll = os.path.join(jxl_dir, "x64-windows", "bin", "jxl.dll")

        redownload = ARGS.force or not os.path.isfile(expected_dll)
        if not redownload and os.path.isfile(version_file):
            with open(version_file, "r") as version_io:
                if version_io.read().strip() != prebuilt_ver:
                    redownload = True
        elif not redownload:
            redownload = True

        if not redownload:
            print_color(Color.CYAN, "Already Downloaded: jxl (prebuilt)")
            return

        if os.path.isdir(jxl_dir):
            print_color(Color.YELLOW, "JXL: Replacing existing libjxl folder with v0.12.0 Windows prebuilt")
            shutil.rmtree(jxl_dir)

        print_color(Color.CYAN, "Downloading \"jxl\" (v0.12.0 prebuilt)")
        file_data = download_file(prebuilt_url, project="jxl")
        if file_data == b"":
            return

        tmp_file = os.path.join(ROOT_DIR, "tmp.jxl-x64-windows.7z")
        if not write_file(tmp_file, file_data, project="jxl"):
            return

        if not extract_file(tmp_file, "7z", "libjxl", jxl_dir, False, project="jxl"):
            return

        with open(version_file, "w") as version_io:
            version_io.write(prebuilt_ver)
        return

    # Linux: clone and build stable v0.12.x from source
    branch = "v0.12.x"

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


def configure_libjxl():
    if SYS_OS == OS.Windows:
        return True

    return cmake_configure(
        "jxl",
        "libjxl",
        [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED_LIBS=ON",
            "-DJPEGXL_ENABLE_FUZZERS=OFF",
            "-DCXX_FUZZERS_SUPPORTED=OFF",
            "-DJPEGXL_ENABLE_DOXYGEN=OFF",
            "-DJPEGXL_ENABLE_MANPAGES=OFF",
            "-DJPEGXL_ENABLE_EXAMPLES=OFF",
            "-DJPEGXL_ENABLE_JNI=OFF",
            "-DJPEGXL_ENABLE_OPENEXR=OFF",
            "-DJPEGXL_ENABLE_SJPEG=OFF",
            "-DJPEGXL_ENABLE_BENCHMARK=OFF",
            "-DBUILD_TESTING=OFF",
            "-DJPEGXL_ENABLE_TOOLS=OFF",
        ],
    )


def build_libjxl():
    if SYS_OS == OS.Windows or ARGS.no_build or "jxl" not in CONFIGURED_PROJECTS:
        return

    set_project("jxl")
    cmake_build_targets("libjxl", ["Release"], targets=["jxl", "jxl_cms", "jxl_threads"])


# =================================================================================================
# sourcepp fast dependency pre-fetching (avoids 12 serial full-history git clones during cmake)


SOURCEPP_DISABLED_DEPS = {"tsl_hat_trie", "libjxl", "libwebp", "qoi", "tinyexr"}


def parse_sourcepp_remote_libs(ext_cmake_path: str) -> List[Tuple[str, str, str]]:
    if not os.path.isfile(ext_cmake_path):
        return []

    with open(ext_cmake_path, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()

    pattern = re.compile(r"add_sourcepp_remote_library\(\s*([^\s)]+)\s+(https?://[^\s)]+)\s+([^\s)]+)")
    deps = []
    for name, repo, ref in pattern.findall(text):
        clean_name = name.replace(":", "_")
        if clean_name in SOURCEPP_DISABLED_DEPS:
            continue
        deps.append((clean_name, repo.rstrip("/"), ref.strip('"\'')))
    return deps


def parse_minizip_clone_repos(cmake_path: str) -> List[Tuple[str, str, str]]:
    if not os.path.isfile(cmake_path):
        return []

    with open(cmake_path, "r", encoding="utf-8", errors="ignore") as f:
        text = f.read()

    pattern = re.compile(r"clone_repo\(\s*([^\s)]+)\s+(https?://[^\s)]+)\s+([^\s)]+)")
    deps = []
    for name, repo, ref in pattern.findall(text):
        deps.append((name, repo.rstrip("/"), ref.strip('"\'')))
    return deps


def prefetch_repo_snapshot(name: str, repo: str, ref: str, cache_dir: str) -> Optional[str]:
    dest_dir = os.path.join(cache_dir, f"{name.lower()}-src")
    ref_file = os.path.join(dest_dir, ".prefetch_ref")

    if not ARGS.force and os.path.isdir(dest_dir) and os.path.isfile(ref_file):
        with open(ref_file, "r", encoding="utf-8", errors="ignore") as f:
            if f.read().strip() == f"{repo}@{ref}":
                return dest_dir

    if os.path.isdir(dest_dir):
        shutil.rmtree(dest_dir)

    repo_clean = repo[:-4] if repo.endswith(".git") else repo
    if repo_clean.startswith("https://github.com/"):
        zip_url = f"{repo_clean}/archive/{ref}.zip"
        data = download_file(zip_url, project=f"sourcepp/{name}")
        if data == b"":
            return None

        tmp_zip = os.path.join(cache_dir, f"tmp.{name.lower()}.zip")
        tmp_extract = os.path.join(cache_dir, f"tmp.{name.lower()}_extract")
        if os.path.isdir(tmp_extract):
            shutil.rmtree(tmp_extract)

        if not write_file(tmp_zip, data, project=f"sourcepp/{name}"):
            return None

        try:
            with ZipFile(tmp_zip) as zf:
                zf.extractall(tmp_extract)
        except Exception as exc:
            record_error(f"sourcepp/{name}: Failed to extract snapshot zip: {exc}")
            return None
        finally:
            if os.path.exists(tmp_zip):
                os.remove(tmp_zip)

        entries = os.listdir(tmp_extract)
        if len(entries) == 1 and os.path.isdir(os.path.join(tmp_extract, entries[0])):
            shutil.move(os.path.join(tmp_extract, entries[0]), dest_dir)
            shutil.rmtree(tmp_extract)
        else:
            shutil.move(tmp_extract, dest_dir)
    else:
        # Non-GitHub repo (e.g. sourceware.org bzip2): shallow git clone
        res = subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", ref, "--single-branch", repo, dest_dir],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if res.returncode != 0:
            return None

    with open(ref_file, "w", encoding="utf-8") as f:
        f.write(f"{repo}@{ref}")
    return dest_dir


def prefetch_sourcepp_deps() -> List[str]:
    sourcepp_dir = os.path.join(ROOT_DIR, "sourcepp")
    cache_dir = os.path.join(sourcepp_dir, "_deps_cache")
    os.makedirs(cache_dir, exist_ok=True)

    ext_deps = parse_sourcepp_remote_libs(os.path.join(sourcepp_dir, "ext", "_ext.cmake"))
    if not ext_deps:
        return []

    t_start = time.monotonic()
    resolved: Dict[str, str] = {}

    # Stage 1: fetch sourcepp's direct remote deps in parallel as GitHub zip snapshots
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(prefetch_repo_snapshot, n, r, ref, cache_dir): n for n, r, ref in ext_deps}
        for fut, name in futs.items():
            path = fut.result()
            if path:
                resolved[name] = path

    # Stage 2: fetch minizip-ng's nested remote deps (zlib, bzip2, liblzma, ppmd, zstd) in parallel
    minizip_dir = resolved.get("minizip-ng")
    if minizip_dir:
        nested_deps = parse_minizip_clone_repos(os.path.join(minizip_dir, "CMakeLists.txt"))
        if nested_deps:
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = {pool.submit(prefetch_repo_snapshot, n, r, ref, cache_dir): n for n, r, ref in nested_deps}
                for fut, name in futs.items():
                    path = fut.result()
                    if path:
                        resolved[name] = path

    # foto_falcon's CMakeLists.txt includes thirdparty/sourcepp/build/_deps/bufferstream-src/include directly
    bs_cache = resolved.get("bufferstream")
    if bs_cache:
        bs_expected = os.path.join(sourcepp_dir, "build", "_deps", "bufferstream-src")
        if not os.path.isdir(bs_expected) or ARGS.force:
            if os.path.isdir(bs_expected):
                shutil.rmtree(bs_expected)
            os.makedirs(os.path.dirname(bs_expected), exist_ok=True)
            shutil.copytree(bs_cache, bs_expected)
        resolved["bufferstream"] = bs_expected

    print_color(Color.GREEN, f"Prefetched {len(resolved)} sourcepp deps ({time.monotonic() - t_start:.1f}s)")

    cmake_args = []
    for name, path in resolved.items():
        cmake_path = path.replace("\\", "/")
        cmake_args.append(f"-DFETCHCONTENT_SOURCE_DIR_{name.upper()}={cmake_path}")
    return cmake_args


def configure_sourcepp():
    prefetch_args = prefetch_sourcepp_deps()
    return cmake_configure(
        "sourcepp",
        "sourcepp",
        [
            "-DSOURCEPP_LIBS_START_ENABLED=OFF",
            "-DSOURCEPP_USE_VTFPP=ON",
            "-DSOURCEPP_VTFPP_SUPPORT_EXR=OFF",
            "-DSOURCEPP_VTFPP_SUPPORT_JXL=OFF",
            "-DSOURCEPP_VTFPP_SUPPORT_QOI=OFF",
            "-DSOURCEPP_VTFPP_SUPPORT_WEBP=OFF",
            # Avoid /GL LTO so sourcepp builds faster and doesn't force /LTCG link restarts on foto_falcon
            "-DCMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE=OFF",
            "-DCMAKE_INTERPROCEDURAL_OPTIMIZATION_RELWITHDEBINFO=OFF",
            "-DCMAKE_INTERPROCEDURAL_OPTIMIZATION_DEBUG=OFF",
        ] + prefetch_args,
    )


def build_sourcepp():
    if ARGS.no_build or "sourcepp" not in CONFIGURED_PROJECTS:
        return

    set_project("sourcepp")
    # Only build sourcepp_vtfpp + its direct deps (skips unused libtomcrypt, libtommath, minizip-ng, etc.)
    cmake_build_targets(
        "sourcepp",
        active_configs(["RelWithDebInfo", "Release", "Debug"]),
        targets=["sourcepp_vtfpp"],
    )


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

    # OPTIONAL: Custom fetch function to run during download stage (e.g. git clone / prebuilt)
    "fetch_func": function_pointer,

    # OPTIONAL: CMake configure function to run as soon as download completes
    "configure_func": function_pointer,

    # OPTIONAL: A compile/setup function to run as soon as configure completes
    "func": function_pointer,

    # OPTIONAL: Task names that must finish building before this task starts building
    "depends_on": ["other_task"],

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
            "func": build_freetype,
            "depends_on": ["vswhere"] if SYS_OS == OS.Windows else [],
        },
        {
            "name": "libjpeg-turbo",
            "url":  "https://github.com/libjpeg-turbo/libjpeg-turbo/archive/refs/tags/3.2.0.zip",
            "file": "libjpeg-turbo-3.2.0.zip",
            "configure_func": configure_jpeg,
            "func": build_jpeg,
        },
        {
            "name": "zlib-ng",
            "url":  "https://github.com/zlib-ng/zlib-ng/archive/refs/tags/2.2.5.zip",
            "file": "zlib-ng-2.2.5.zip",
            "configure_func": configure_zlib,
            "func": build_zlib,
        },
        {
            "name": "libspng",
            "url":  "https://github.com/felixbuenemann/libspng/archive/refs/heads/apng-support.zip",
            "file": "libspng-apng-support.zip",
            "func": build_libspng,
            "depends_on": ["zlib-ng"],
        },
        {
            "name": "libwebp",
            "url":  "https://github.com/webmproject/libwebp/archive/refs/heads/main.zip",
            "file": "libwebp-main.zip",
            "configure_func": configure_libwebp,
            "func": build_libwebp,
        },
        {
            "name": "ckdl",
            "url":  "https://github.com/tjol/ckdl/archive/refs/heads/main.zip",
            "file": "ckdl-main.zip",
            "configure_func": configure_ckdl,
            "func": build_ckdl,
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
            "configure_func": configure_libjxl,
            "func": build_libjxl,
        },
        {
            "name": "sourcepp",
            "url":  "https://github.com/craftablescience/sourcepp/archive/refs/tags/v2026.11.1.zip",
            "file": "sourcepp-2026.11.1.zip",
            "configure_func": configure_sourcepp,
            "func": build_sourcepp,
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

    # 1. Custom fetch functions (like prebuilt Windows jxl / Linux git clone)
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

    # Defer interactive user extraction to main thread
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


def configure_item(item: dict):
    name = item.get("name", "")
    if is_lib_built(name):
        return

    configure_func = item.get("configure_func")
    if configure_func:
        try:
            configure_func()
        except Exception as exc:
            record_error(f"{name}: Configure function crashed: {exc}")


def build_item(item: dict):
    name = item.get("name", "")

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
        if name != "vswhere" and is_lib_built(name):
            print_color(Color.CYAN, f"Already Built: {name}")
            return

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
        clean_sub = "objs" if name == "freetype" else "build"
        build_path = os.path.join(ROOT_DIR, folder_name, clean_sub)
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

    all_tasks = TASK_LIST[SYS_OS] + TASK_LIST[OS.Any]
    if ARGS.target is not None:
        active_tasks = [item for item in all_tasks if item.get("name", "") in ARGS.target]
    else:
        active_tasks = all_tasks

    active_names = {item["name"] for item in active_tasks}
    build_tasks = [item for item in active_tasks if item.get("func") or item.get("user_extract")]

    t0 = time.monotonic()
    print_color(Color.GREEN, f"\n--- Running Pipelined Fetch -> Configure -> Build ({', '.join(BUILD_CONFIGS)}) ---\n")

    # Pipelined execution:
    # - fetch_pool downloads & extracts every library concurrently
    # - as soon as a library finishes downloading, it immediately configures in configure_pool
    # - as soon as a library finishes configuring, it enters ready_queue for the main thread to build with full /MP
    ready_queue: "queue.Queue[Optional[dict]]" = queue.Queue()
    completed_builds = set()
    deferred_builds: List[dict] = []

    def try_release_deferred():
        still_waiting = []
        for item in deferred_builds:
            deps = [d for d in item.get("depends_on", []) if d in active_names]
            if all(d in completed_builds for d in deps):
                ready_queue.put(item)
            else:
                still_waiting.append(item)
        deferred_builds[:] = still_waiting

    def enqueue_for_build(item: dict):
        if ARGS.no_build or not (item.get("func") or item.get("user_extract")):
            return
        ready_queue.put(item)

    with ThreadPoolExecutor(max_workers=8) as fetch_pool, ThreadPoolExecutor(max_workers=6) as config_pool:
        config_futures = []
        fetch_futures = []

        def fetch_then_configure(item: dict):
            submitted_cfg = False
            try:
                fetch_item(item)
                if not ARGS.no_build and item.get("configure_func"):
                    def run_cfg(it=item):
                        try:
                            configure_item(it)
                        finally:
                            enqueue_for_build(it)
                    with PRINT_LOCK:
                        config_futures.append(config_pool.submit(run_cfg))
                    submitted_cfg = True
            except Exception as exc:
                record_error(f"{item.get('name', 'unknown')}: Fetch stage crashed: {exc}")
            finally:
                if not submitted_cfg:
                    enqueue_for_build(item)

        for item in active_tasks:
            fetch_futures.append(fetch_pool.submit(fetch_then_configure, item))

        if not ARGS.no_build:
            remaining_builds = len(build_tasks)
            while remaining_builds > 0:
                item = ready_queue.get()
                if item is None:
                    break

                deps = [d for d in item.get("depends_on", []) if d in active_names]
                if not all(d in completed_builds for d in deps):
                    deferred_builds.append(item)
                    continue

                build_item(item)
                completed_builds.add(item["name"])
                remaining_builds -= 1
                try_release_deferred()

        # Ensure all download-only tasks (e.g. ffmpeg, mpv, SDL3, FreeImageRe, glm) finish before exiting
        for fut in fetch_futures:
            try:
                fut.result()
            except Exception as exc:
                record_error(f"Fetch thread failed: {exc}")

        for fut in config_futures:
            try:
                fut.result()
            except Exception as exc:
                record_error(f"Configure thread failed: {exc}")

    errors_str = "Error" if len(ERROR_LIST) == 1 else "Errors"
    if len(ERROR_LIST) > 0:
        print("\n---------------------------------------------------------")
        sys.stderr.write(f"\n{len(ERROR_LIST)} {errors_str}:\n")
        for err in ERROR_LIST:
            sys.stderr.write(err)

    print(f"\n"
          f"---------------------------------------------------------\n"
          f" Finished in {time.monotonic() - t0:.1f}s - {len(ERROR_LIST)} {errors_str}\n"
          f"---------------------------------------------------------\n")

    if len(ERROR_LIST) > 0:
        sys.exit(1)


if __name__ == "__main__":
    ARGS = parse_args()
    main()
