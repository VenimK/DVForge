"""
prereqs.py — detect the build toolchains on this machine and, when something
is missing, say exactly how to get it for the current OS.

The versions mirror rustdesk-builder-v2's workflows:
    Rust 1.75 · Flutter 3.24.5 · LLVM 15 · NDK r28c · vcpkg (pinned commit)

We only *detect and advise* here — nothing is installed automatically, because
these are large system-wide toolchains a person should install deliberately.
"""

import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time


PINNED = {
    "rust": "1.75",
    "flutter": "3.24.5",
    "llvm": "15.0.6",
    "ndk": "r28c",
}


def _system():
    s = platform.system()
    return {"Darwin": "macOS"}.get(s, s)


def _which(name):
    return shutil.which(name)


def _run_version(cmd):
    """Run a --version-style command, return first line of output or None."""
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.STDOUT, timeout=20,
            encoding="utf-8", errors="replace",
        )
        return out.strip().splitlines()[0] if out.strip() else ""
    except Exception:
        return None


# ---------------------------------------------------------------------------
# individual checks — each returns a status dict
# ---------------------------------------------------------------------------

def _status(present, version="", path="", note="", hint=""):
    return {"present": bool(present), "version": version or "",
            "path": path or "", "note": note or "", "hint": hint or ""}


def check_git():
    p = _which("git")
    return _status(p, _run_version(["git", "--version"]) or "", p or "",
                   hint=_install_hint("git"))


def check_python():
    # Report the interpreter actually running DVForge. On Windows,
    # shutil.which("python3") often hits the Microsoft Store stub
    # (WindowsApps\python3.exe), which is not a usable Python.
    exe = os.path.abspath(sys.executable) if sys.executable else ""
    ver = "Python " + platform.python_version()
    if exe and os.path.isfile(exe):
        return _status(True, ver, exe)
    p = shutil.which("python") or shutil.which("python3") or ""
    return _status(True, ver, p)


def check_rust():
    rc = _which("rustc")
    cg = _which("cargo")
    if not (rc and cg):
        return _status(False, hint=_install_hint("rust"))
    ver = _run_version(["rustc", "--version"]) or ""
    note = ""
    if PINNED["rust"] not in ver:
        note = f"Workflows pin {PINNED['rust']}; rustup can add it: rustup toolchain install {PINNED['rust']}"
    return _status(True, ver, rc, note=note)


def check_rust_target():
    """On Windows, verify the default Rust target is x86_64-pc-windows-msvc.
    The builder always enforces MSVC (matching the official CI); the GNU
    target requires gcc.exe (MinGW) which most setups don't have."""
    if _system() != "Windows":
        return _status(True, note="N/A on non-Windows hosts.")
    try:
        out = subprocess.check_output(
            ["rustup", "show"], stderr=subprocess.STDOUT, timeout=20,
            encoding="utf-8", errors="replace",
        )
    except Exception:
        return _status(False, hint="Install rustup: https://rustup.rs")
    show = out or ""
    has_msvc = "windows-msvc" in show
    has_pinned = PINNED["rust"] in show
    if has_msvc and has_pinned:
        return _status(True, f"{PINNED['rust']} x86_64-pc-windows-msvc", "",
                       note="Pinned Rust + MSVC target — matches official CI.")
    if has_msvc and not has_pinned:
        return _status(
            True, "x86_64-pc-windows-msvc", "",
            note=f"MSVC target present but Rust {PINNED['rust']} not installed.",
            hint=f"The builder will install it automatically, or run:\n"
                 f"  rustup toolchain install {PINNED['rust']}-x86_64-pc-windows-msvc\n"
                 f"  rustup default {PINNED['rust']}-x86_64-pc-windows-msvc",
        )
    return _status(
        False, "", "",
        note="Default Rust target is not windows-msvc.",
        hint="Switch to MSVC (the builder will do this automatically):\n"
             f"  rustup toolchain install {PINNED['rust']}-x86_64-pc-windows-msvc\n"
             f"  rustup default {PINNED['rust']}-x86_64-pc-windows-msvc\n"
             "  (requires Visual Studio Build Tools with C++ workload)",
    )


# Flutter's launcher takes an exclusive startup lock. Boot fires several
# dependency scans at once (/api/toolchains, /api/matrix, /api/prereqs), and
# each used to spawn its own `flutter --version`. On a cold SDK the first one
# initialises the Flutter tool; the others wait on the lock, hit the hard
# subprocess timeout, and were reported as "not installed" even though the SDK
# was present. The next re-scan (single probe) then succeeded. Serialise the
# probe and share the result so all concurrent scans agree.
_FLUTTER_PROBE_COND = threading.Condition()
_FLUTTER_PROBE_CACHE = {"key": None, "at": 0.0, "status": None}
_FLUTTER_PROBE_RUNNING = False
_FLUTTER_PROBE_SEQ = 0
_FLUTTER_PROBE_LAST = None
_FLUTTER_PROBE_TTL = 30.0
_FLUTTER_PROBE_TIMEOUT = 30
# The web UI aborts an API call after 60 s. Cap the total probe time across
# the portable SDK and the PATH fallback so a hung launcher cannot exceed it.
_FLUTTER_PROBE_BUDGET = 55.0


def invalidate_flutter_probe():
    """Drop the cached `flutter --version` result (call after install/remove)."""
    with _FLUTTER_PROBE_COND:
        _FLUTTER_PROBE_CACHE.update(key=None, at=0.0, status=None)


def _flutter_probe_candidates():
    """Executables to try, portable .toolchains copy first, then PATH."""
    from . import toolchains
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    home = toolchains.find_flutter_home(root)
    candidates = []
    if home:
        cand = os.path.join(home, "bin", "flutter.bat" if _system() == "Windows"
                            else "flutter")
        if os.path.isfile(cand):
            candidates.append(cand)
    on_path = _which("flutter")
    if on_path:
        key = os.path.normcase(os.path.abspath(on_path))
        if all(os.path.normcase(os.path.abspath(c)) != key for c in candidates):
            candidates.append(on_path)
    return candidates


def _probe_flutter(exe, timeout=_FLUTTER_PROBE_TIMEOUT):
    """Run `flutter --version`, returning a status dict or None if unusable.

    Parse the whole output rather than only its first line: a cold Flutter can
    print progress ("Building flutter tool...", "Waiting for another flutter
    command...") before the actual version.
    """
    try:
        proc = subprocess.run(
            [exe, "--version"], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        out = proc.stdout or ""
    except Exception:
        out = ""
    fl_m = re.search(r"Flutter\s+(\d+)\.(\d+)\.(\d+)[^\r\n]*", out)
    if not fl_m:
        return None
    ver = fl_m.group(0).strip()
    dart_m = re.search(r"Dart\s+(\d+)\.(\d+)\.(\d+)", out)
    dart_ver = tuple(int(x) for x in dart_m.groups()) if dart_m else None
    fl_ver = tuple(int(x) for x in fl_m.groups())
    too_old = ((dart_ver is not None and dart_ver < (3, 5, 0))
               or (dart_ver is None and fl_ver < (3, 24, 0)))
    if too_old:
        shown = ("Dart " + ".".join(str(x) for x in dart_ver) if dart_ver
                 else ver)
        return _status(
            False, ver, exe,
            note=f"{shown} is too old for extended_text 14.0.0 (needs Dart >= 3.5.0).",
            hint=_install_hint("flutter"),
        )
    note = ""
    if PINNED["flutter"] not in out:
        note = f"Workflows use Flutter {PINNED['flutter']}."
    return _status(True, ver, exe, note=note)


def check_flutter():
    # Prefer the portable 3.24.5 copy. Homebrew/system Flutter often sits
    # earlier on PATH and is too old for extended_text 14.0.0 (Dart >= 3.5).
    candidates = _flutter_probe_candidates()
    if not candidates:
        return _status(False, hint=_install_hint("flutter"))
    global _FLUTTER_PROBE_RUNNING, _FLUTTER_PROBE_SEQ, _FLUTTER_PROBE_LAST
    key = tuple(os.path.normcase(os.path.abspath(c)) for c in candidates)
    with _FLUTTER_PROBE_COND:
        seq = _FLUTTER_PROBE_SEQ
        # Concurrent boot scans wait for the one probe already in flight and
        # share its result, instead of spawning their own.
        while _FLUTTER_PROBE_RUNNING:
            _FLUTTER_PROBE_COND.wait()
            if _FLUTTER_PROBE_SEQ > seq:
                return dict(_FLUTTER_PROBE_LAST)
        cached = _FLUTTER_PROBE_CACHE
        if (cached["key"] == key
                and time.monotonic() - cached["at"] < _FLUTTER_PROBE_TTL
                and cached["status"] is not None):
            return dict(cached["status"])
        _FLUTTER_PROBE_RUNNING = True
        try:
            status = None
            deadline = time.monotonic() + _FLUTTER_PROBE_BUDGET
            for exe in candidates:
                remaining = deadline - time.monotonic()
                if remaining <= 1:
                    break
                status = _probe_flutter(
                    exe, min(_FLUTTER_PROBE_TIMEOUT, remaining))
                if status is not None:
                    break
            if status is None:
                status = _status(
                    False, "", candidates[0],
                    note="Flutter SDK files were found, but `flutter --version` "
                         "did not answer (it may still be initialising). Click "
                         "re-scan in a moment.",
                    hint=_install_hint("flutter"),
                )
            _FLUTTER_PROBE_LAST = status
            _FLUTTER_PROBE_SEQ += 1
            # Cache successes only. A later scan (e.g. the wizard's sequential
            # environment check) must be able to retry a transient failure.
            if status.get("present"):
                _FLUTTER_PROBE_CACHE.update(key=key, at=time.monotonic(),
                                            status=status)
        finally:
            _FLUTTER_PROBE_RUNNING = False
            _FLUTTER_PROBE_COND.notify_all()
        return dict(status)


def _find_msvc_cl():
    """Locate MSVC cl.exe via vswhere (Windows only)."""
    if _system() != "Windows":
        return None
    pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = os.path.join(pf, "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if not os.path.isfile(vswhere):
        return None
    try:
        out = subprocess.check_output(
            [vswhere, "-latest", "-products", "*",
             "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
             "-find", r"**\Hostx64\x64\cl.exe"],
            encoding="utf-8", errors="replace", timeout=20).strip()
        if out:
            return out.splitlines()[0].strip()
        # Fallback: installation path + walk for cl.exe
        root = subprocess.check_output(
            [vswhere, "-latest", "-products", "*",
             "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
             "-property", "installationPath"],
            encoding="utf-8", errors="replace", timeout=20).strip()
        if root and os.path.isdir(root):
            tools = os.path.join(root, "VC", "Tools", "MSVC")
            if os.path.isdir(tools):
                for ver in sorted(os.listdir(tools), reverse=True):
                    cl = os.path.join(tools, ver, "bin", "Hostx64", "x64", "cl.exe")
                    if os.path.isfile(cl):
                        return cl
    except Exception:
        pass
    return None


def check_clang():
    """Detect a host C/C++ compiler.

    Linux/macOS: clang, gcc, or cc on PATH.
    Windows: MSVC (cl.exe) is the real requirement for RustDesk builds —
    clang/gcc are optional. Without this, the sidebar shows a false red
    "C/C++ compiler (clang/gcc) not found" even when VS Build Tools are
    installed (which is the normal Windows setup).
    """
    for name in ("clang", "cc", "gcc"):
        p = _which(name)
        if p:
            return _status(True, _run_version([name, "--version"]) or name, p)
    # Windows: accept MSVC toolset (what Rust's windows-msvc target uses).
    if _system() == "Windows":
        cl = _which("cl") or _find_msvc_cl()
        if cl:
            return _status(True, "MSVC (cl.exe)", cl,
                           note="Visual C++ toolset — used by Rust windows-msvc.")
        # Same signal as check_msbuild: VC++ component present even if cl path
        # lookup failed (vswhere version differences).
        msb = check_msbuild()
        if msb.get("present"):
            return _status(True, "MSVC (via VS Build Tools)", msb.get("path") or "",
                           note="Visual C++ toolset available (link.exe/MSBuild).")
    return _status(False, hint=_install_hint("clang"))

def _dir_has_libclang(d):
    """True if directory d contains a libclang shared library."""
    if not d or not os.path.isdir(d):
        return False
    names = ("libclang.dll", "libclang.dylib", "libclang.so")
    if any(os.path.isfile(os.path.join(d, n)) for n in names):
        return True
    # versioned sonames, e.g. libclang.so.15 / libclang.so.15.0.6
    try:
        return any(n.startswith("libclang.so.")
                   for n in os.listdir(d)
                   if os.path.isfile(os.path.join(d, n)))
    except OSError:
        return False


def _find_toolchains_libclang():
    """Look under .toolchains/llvm for a libclang library; return its dir."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    base = os.path.join(root, ".toolchains", "llvm")
    if not os.path.isdir(base):
        return None
    # common spots first (bin/ from the pip path, lib/ from the tarballs),
    # then a shallow walk as a fallback.
    for sub in ("bin", "lib"):
        d = os.path.join(base, sub)
        if _dir_has_libclang(d):
            return d
    for dp, _dirs, _files in os.walk(base):
        if _dir_has_libclang(dp):
            return dp
    return None

def check_llvm():
    # RustDesk's bindgen/ffigen only needs *libclang*, not a full clang
    # toolchain. On Windows we install just libclang.dll (via pip) into
    # .toolchains/llvm, so there is deliberately no clang.exe to find — detect
    # the library itself, not only a clang binary.
    #
    # 1) explicit LIBCLANG_PATH wins (set by the auto-installer's env.json).
    lc = os.environ.get("LIBCLANG_PATH", "")
    if _dir_has_libclang(lc):
        return _status(True, f"libclang ({PINNED['llvm']})", lc)
    # 2) a libclang under our managed .toolchains/llvm tree.
    tc = _find_toolchains_libclang()
    if tc:
        return _status(True, f"libclang ({PINNED['llvm']})", tc)
    # 3) fall back to a real clang / llvm-config on PATH (Linux/macOS system
    #    installs, or a full LLVM tarball whose bin/ is on PATH).# RustDesk's bindgen wants libclang; look for llvm-config or clang
    p = _which("llvm-config") or _which("clang")
    if not p:
        return _status(False, hint=_install_hint("llvm"))
    ver = _run_version([os.path.basename(p), "--version"]) or ""
    note = ""
    if PINNED["llvm"] not in ver:
        note = (f"Workflows pin LLVM {PINNED['llvm']}; newer versions can "
                f"cause bindgen/libclang issues. Use the auto-installer "
                f"or install LLVM {PINNED['llvm']} and set LIBCLANG_PATH.")
    return _status(True, ver, p, note=note)


# Must match the baseline in vcpkg.json and the official CI's VCPKG_COMMIT_ID.
VCPKG_COMMIT = "120deac3062162151622ca4860575a33844ba10b"


def check_vcpkg():
    root = os.environ.get("VCPKG_ROOT")
    exe = None
    if root:
        cand = os.path.join(root, "vcpkg.exe" if _system() == "Windows" else "vcpkg")
        if os.path.exists(cand):
            exe = cand
    exe = exe or _which("vcpkg")
    if not exe:
        return _status(False, hint=_install_hint("vcpkg"))

    # vcpkg itself is a git repo; the build requires a specific commit.
    vcpkg_root = root or (os.path.dirname(exe) if exe else None)
    note = ""
    if vcpkg_root and os.path.isdir(os.path.join(vcpkg_root, ".git")):
        try:
            cur = subprocess.check_output(
                ["git", "-C", vcpkg_root, "rev-parse", "HEAD"],
                text=True, stderr=subprocess.PIPE, timeout=10
            ).strip()
            if cur != VCPKG_COMMIT:
                note = (f"vcpkg is on {cur[:8]}, but {VCPKG_COMMIT[:8]} is "
                        f"required. The build will switch the checkout.")
        except Exception:
            pass
    return _status(True, _run_version([exe, "version"]) or "vcpkg", exe,
                   note=note or "vcpkg will be checked out to the pinned commit at build time.")


def check_msbuild():
    if _system() != "Windows":
        return _status(False, note="Windows only.")
    p = _which("msbuild") or _which("MSBuild")
    if p:
        return _status(True, _run_version([p, "-version"]) or "MSBuild", p)
    # Use vswhere (ships with any VS/Build Tools install) to find MSBuild + the
    # MSVC toolset. This is what tells us link.exe is available for Rust.
    pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = os.path.join(pf, "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if os.path.exists(vswhere):
        try:
            out = subprocess.check_output(
                [vswhere, "-latest", "-products", "*",
                 "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                 "-property", "installationPath"],
                encoding="utf-8", errors="replace", timeout=20).strip()
            if out:
                # find MSBuild.exe under the install for a version string
                msb = ""
                for root, _dirs, files in os.walk(os.path.join(out, "MSBuild")):
                    if "MSBuild.exe" in files:
                        msb = os.path.join(root, "MSBuild.exe"); break
                return _status(True, "VC++ Build Tools + MSBuild", msb or out,
                               note="MSVC linker (link.exe) available for Rust.")
        except Exception:
            pass
    # fall back to a directory heuristic
    guess = os.path.join(pf, "Microsoft Visual Studio")
    present = os.path.isdir(guess)
    return _status(present, "Visual Studio detected" if present else "",
                   guess if present else "", hint=_install_hint("msbuild"))


def check_java():
    p = _which("java")
    if not p:
        return _status(False, hint=_install_hint("java"))
    return _status(True, _run_version(["java", "-version"]) or "java", p)


def _ndk_valid(path):
    """True if path looks like a real NDK root (has toolchains/)."""
    return os.path.isdir(os.path.join(path, "toolchains"))


def _ndk_resolve(path):
    """Resolve the real NDK root from a possibly-stale path.

    macOS DMG: NDK is inside a .app bundle at Contents/NDK/.
    Windows/Linux zip: NDK is nested under android-ndk-r28c/.
    """
    if _ndk_valid(path):
        return path
    # macOS: look inside .app bundles
    if _system() == "macOS":
        for child in sorted(os.listdir(path)):
            if child.endswith(".app"):
                inner = os.path.join(path, child, "Contents", "NDK")
                if _ndk_valid(inner):
                    return inner
    # All platforms: search one level down for a nested NDK root
    try:
        for child in sorted(os.listdir(path)):
            p = os.path.join(path, child)
            if _ndk_valid(p):
                return p
    except OSError:
        pass
    return path


def check_android_ndk():
    # Windows is still unsupported (MSYS2 Perl breaks openssl-sys). macOS
    # can install the NDK darwin.dmg and build APKs.
    if _system() == "Windows":
        return _status(False, note="Android builds are not supported on Windows.")
    # NDK is found via env or inside the Android SDK
    for var in ("ANDROID_NDK_HOME", "ANDROID_NDK_ROOT", "NDK_HOME"):
        v = os.environ.get(var)
        if v and os.path.isdir(v):
            v = _ndk_resolve(v)
            return _status(True, os.path.basename(v.rstrip("/\\")), v)
    sdk = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME")
    if sdk:
        ndk_dir = os.path.join(sdk, "ndk")
        if os.path.isdir(ndk_dir):
            versions = sorted(os.listdir(ndk_dir))
            if versions:
                return _status(True, versions[-1], os.path.join(ndk_dir, versions[-1]))
    return _status(False, hint=_install_hint("android_ndk"))


def _sdk_valid(path):
    """True when path has platforms/android-* (enough for flutter build apk)."""
    plat = os.path.join(path or "", "platforms")
    if not os.path.isdir(plat):
        return False
    try:
        return any(n.startswith("android-") for n in os.listdir(plat))
    except OSError:
        return False


def check_android_sdk():
    if _system() == "Windows":
        return _status(False, note="Android builds are not supported on Windows.")
    for var in ("ANDROID_SDK_ROOT", "ANDROID_HOME", "ANDROID_SDK_HOME"):
        v = os.environ.get(var)
        if v and _sdk_valid(v):
            return _status(True, os.path.basename(v.rstrip("/\\")), v)
    for cand in (
        os.path.expanduser("~/Library/Android/sdk"),
        os.path.expanduser("~/Android/Sdk"),
        "/opt/android-sdk",
        "/opt/homebrew/share/android-commandlinetools",
    ):
        if _sdk_valid(cand):
            return _status(True, os.path.basename(cand.rstrip("/\\")), cand)
    return _status(False, hint=_install_hint("android_sdk"))


def check_xcode():
    if _system() != "macOS":
        return _status(False, note="macOS only.")
    p = _which("xcodebuild")
    if p:
        version = _run_version(["xcodebuild", "-version"])
        return _status(bool(version), version or "", p,
                       hint="Select a full Xcode installation with xcode-select; command-line tools alone are insufficient")
    return _status(False, hint=_install_hint("xcode"))


def check_rpmbuild():
    p = _which("rpmbuild")
    if p:
        return _status(True, _run_version(["rpmbuild", "--version"]) or "rpmbuild", p)
    return _status(False, hint=_install_hint("rpmbuild"))


def check_appimage_builder():
    p = _which("appimage-builder")
    from . import appimage_container
    if p and appimage_container.is_wrapper(p):
        if appimage_container.ready():
            return _status(True, "rootless packaging container", p)
        return _status(False, hint="Auto install: prepare the AppImage packaging container")
    if p:
        if not _which("apt-key"):
            return _status(False, hint="Auto install: legacy AppImage builder requires the packaging container on this host")
        return _status(True, "appimage-builder", p)
    return _status(False, hint=_install_hint("appimage_builder"))


def check_sccache():
    p = _which("sccache")
    if not p:
        return _status(False, hint=_install_hint("sccache"))
    ver = _run_version(["sccache", "--version"]) or "sccache"
    return _status(True, ver, p, note="Optional: speeds up Rust/C++ rebuilds significantly.")


def nuget_has_org_source(nuget_exe=None):
    """True if nuget.exe has nuget.org (or api.nuget.org) as a package source."""
    exe = nuget_exe or _which("nuget")
    if not exe:
        return False
    try:
        out = subprocess.check_output(
            [exe, "sources", "list"],
            stderr=subprocess.STDOUT, timeout=30,
            encoding="utf-8", errors="replace",
        )
    except Exception:
        return False
    low = out.lower()
    return "nuget.org" in low or "api.nuget.org" in low


def ensure_nuget_org(nuget_exe=None, log=None):
    """Register nuget.org if missing. Safe to call repeatedly.

    Chocolatey's nuget.exe often ships with an empty source list, which makes
    every restore fail with 'Unable to find version …'.
    """
    log = log or (lambda _m: None)
    exe = nuget_exe or _which("nuget")
    if not exe:
        log("  ! nuget not found — cannot configure package sources")
        return False
    try:
        out = subprocess.check_output(
            [exe, "sources", "list"],
            stderr=subprocess.STDOUT, timeout=30,
            encoding="utf-8", errors="replace",
        )
    except Exception as e:
        log(f"  · could not list nuget sources: {e}")
        return False
    low = out.lower()
    if "nuget.org" in low or "api.nuget.org" in low:
        if "nuget.org" in low and "[disabled]" in low:
            log("  · enabling nuget.org package source")
            try:
                subprocess.check_call(
                    [exe, "sources", "Enable", "-Name", "nuget.org"],
                    timeout=30)
            except Exception as e:
                log(f"  · enable nuget.org failed: {e}")
                return False
        return True
    log("  · adding nuget.org package source")
    try:
        subprocess.check_call(
            [exe, "sources", "Add",
             "-Name", "nuget.org",
             "-Source", "https://api.nuget.org/v3/index.json"],
            timeout=30)
        return True
    except Exception as e:
        log(f"  · add nuget.org failed: {e}")
        return False


def check_nuget():
    """NuGet CLI — required to restore WiX packages for Windows MSI builds."""
    if _system() != "Windows":
        return _status(False, note="Windows only (MSI packaging).")
    p = _which("nuget")
    if not p:
        return _status(False, hint=_install_hint("nuget"))
    ver = _run_version(["nuget", "help"]) or "nuget"
    if not nuget_has_org_source(p):
        # Auto-fix empty source lists so a re-scan flips green without a
        # manual `nuget sources Add` (common after Chocolatey nuget install).
        if ensure_nuget_org(p):
            return _status(True, ver, p,
                           note="nuget.org source registered (was missing).")
        return _status(
            False, ver, p,
            note="nuget.org package source missing — WiX restore will fail.",
            hint="Run: nuget sources Add -Name nuget.org "
                 "-Source https://api.nuget.org/v3/index.json")
    return _status(True, ver, p, note="Needed for MSI / WiX package restore.")


def check_dotnet():
    """ .NET SDK — required to resolve WixToolset.Sdk for MSI (WiX 4). """
    if _system() != "Windows":
        return _status(False, note="Windows only (MSI / WiX 4 packaging).")
    p = _which("dotnet")
    if not p:
        # Common install location not yet on PATH for this process
        for cand in (
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                         "dotnet", "dotnet.exe"),
            r"C:\Program Files\dotnet\dotnet.exe",
        ):
            if os.path.isfile(cand):
                p = cand
                break
    if not p:
        return _status(False, hint=_install_hint("dotnet"))
    # Prefer listing SDKs — runtime-only installs have no SDKs and cannot
    # restore WixToolset.Sdk.
    try:
        out = subprocess.check_output(
            [p, "--list-sdks"],
            stderr=subprocess.STDOUT, timeout=20,
            encoding="utf-8", errors="replace",
        ).strip()
    except Exception:
        out = ""
    if not out:
        ver = _run_version([p, "--version"]) or "dotnet"
        return _status(
            False, ver, p,
            note="dotnet found but no SDK installed (runtime only?). "
                 "WiX 4 needs an SDK (e.g. .NET 8).",
            hint=_install_hint("dotnet"))
    # First line like: "8.0.423 [C:\Program Files\dotnet\sdk]"
    first = out.splitlines()[0].strip()
    return _status(True, first, p,
                   note="Needed for WiX Toolset SDK 4.x (Windows MSI).")


def _is_windows_system_convert(path):
    """True for C:\\Windows\\System32\\convert.exe (NTFS tool, not ImageMagick)."""
    if not path:
        return False
    if os.path.basename(path).lower() not in ("convert", "convert.exe"):
        return False
    windir = os.path.normcase(os.environ.get("WINDIR", r"C:\Windows"))
    return os.path.normcase(os.path.abspath(path)).startswith(windir + os.sep)


def imagemagick_version(path):
    """Return the version line if *path* is a real ImageMagick binary, else None.

    Windows ``convert.exe`` is a disk utility; never treat it as ImageMagick.
    """
    if not path or not os.path.isfile(path):
        return None
    if _is_windows_system_convert(path):
        return None
    try:
        out = subprocess.check_output(
            [path, "-version"], stderr=subprocess.STDOUT, timeout=15,
            encoding="utf-8", errors="replace",
        )
    except Exception:
        return None
    if "ImageMagick" not in out:
        return None
    line = out.strip().splitlines()[0] if out.strip() else "ImageMagick"
    return line


def find_imagemagick():
    """Absolute path to ImageMagick ``magick`` (or Unix ``convert``), or None.

    Search order:
      1. ``magick`` on PATH (must actually be ImageMagick)
      2. ``.toolchains/imagemagick`` (portable / Inno per-user install)
      3. ``C:\\Program Files\\ImageMagick*\\magick.exe``
      4. Chocolatey shim (``C:\\ProgramData\\chocolatey\\bin\\magick.exe``)
      5. Unix-only: ``convert`` on PATH, if it is ImageMagick
    """
    exe = "magick.exe" if _system() == "Windows" else "magick"
    candidates = []

    on_path = _which("magick")
    if on_path:
        candidates.append(on_path)

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    tc = os.path.join(root, ".toolchains", "imagemagick")
    if os.path.isdir(tc):
        candidates.extend((
            os.path.join(tc, exe),
            os.path.join(tc, "bin", exe),
        ))
        try:
            for child in os.listdir(tc):
                d = os.path.join(tc, child)
                if os.path.isdir(d):
                    candidates.append(os.path.join(d, exe))
                    candidates.append(os.path.join(d, "bin", exe))
        except OSError:
            pass

    if _system() == "Windows":
        for env_key, fallback in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            base = os.environ.get(env_key) or fallback
            if not os.path.isdir(base):
                continue
            try:
                for name in os.listdir(base):
                    if name.lower().startswith("imagemagick"):
                        candidates.append(os.path.join(base, name, "magick.exe"))
            except OSError:
                pass
        candidates.append(
            os.path.join(r"C:\ProgramData", "chocolatey", "bin", "magick.exe"))
    else:
        conv = _which("convert")
        if conv:
            candidates.append(conv)

    seen = set()
    for cand in candidates:
        if not cand:
            continue
        key = os.path.normcase(os.path.abspath(cand))
        if key in seen:
            continue
        seen.add(key)
        if imagemagick_version(cand):
            return os.path.abspath(cand)
    return None


def check_imagemagick():
    """ImageMagick — needed for icon/logo resizing and ICO/ICNS generation."""
    p = find_imagemagick()
    if not p:
        return _status(False, hint=_install_hint("imagemagick"))
    ver = imagemagick_version(p) or "ImageMagick"
    return _status(True, ver, p,
                   note="Required for custom icon/logo branding.")


def check_iconutil():
    """iconutil — macOS only, creates .icns from iconset."""
    if _system() != "macOS":
        return _status(False, note="macOS only.")
    p = _which("iconutil")
    if p:
        return _status(True, "iconutil", p,
                       note="Required for custom macOS .icns icon.")
    return _status(False, hint=_install_hint("iconutil"))


def check_potrace():
    """potrace — optional, converts PNG logos to SVG."""
    p = _which("potrace")
    if p:
        return _status(True, _run_version(["potrace", "--version"]) or "potrace",
                       p, note="Optional: converts PNG logos to SVG for in-app display.")
    return _status(False, hint=_install_hint("potrace"))


def check_cmake():
    """cmake — required by vcpkg and native builds."""
    p = _which("cmake")
    if p:
        return _status(True, _run_version(["cmake", "--version"]) or "cmake", p,
                       note="Required for vcpkg and native C/C++ builds.")
    return _status(False, hint=_install_hint("cmake"))


def check_ninja():
    """ninja — required by vcpkg/cmake as a build backend."""
    p = _which("ninja")
    if p:
        return _status(True, _run_version(["ninja", "--version"]) or "ninja", p,
                       note="Required by vcpkg/cmake (NMake/Ninja backend).")
    return _status(False, hint=_install_hint("ninja"))


def find_nasm():
    """Locate a usable nasm binary.

    Chocolatey's nasm package is an NSIS wrapper whose installer never touches
    the Machine PATH (it only sets PATH inside its own shell via nasmpath.bat),
    so shutil.which alone misses real installs -- probe the known install dirs
    too. Also matches .toolchains/nasm once env.json has it on PATH."""
    p = _which("nasm")
    if p:
        return p
    if _system() == "Windows":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        for cand in (
            os.path.join(pf, "nasm", "nasm.exe"),
            os.path.join(pf, "NASM", "nasm.exe"),
        ):
            if os.path.isfile(cand):
                return cand
    return None


def check_nasm():
    """nasm — required for OpenSSL assembly optimizations."""
    p = find_nasm()
    if p:
        return _status(True, _run_version([p, "--version"]) or "nasm", p,
                       note="Required for OpenSSL asm optimisations.")
    return _status(False, hint=_install_hint("nasm"))

def check_pkgconfig():
    """pkg-config — required for native library discovery."""
    p = _which("pkg-config")
    if p:
        return _status(True, _run_version(["pkg-config", "--version"]) or "pkg-config", p,
                       note="Required for native library discovery (vcpkg, openssl).")
    return _status(False, hint=_install_hint("pkgconfig"))


def check_create_dmg():
    """create-dmg — required for macOS .dmg packaging."""
    if _system() != "macOS":
        return _status(False, note="macOS only.")
    p = _which("create-dmg")
    if p:
        return _status(True, "create-dmg", p,
                       note="Required for macOS .dmg packaging.")
    return _status(False, hint=_install_hint("create_dmg"))


def check_cocoapods():
    """CocoaPods (pod) — required by flutter build macos."""
    if _system() != "macOS":
        return _status(False, note="macOS only.")
    p = _which("pod")
    if p:
        return _status(True, _run_version(["pod", "--version"]) or "CocoaPods", p,
                       note="Required by 'flutter build macos'.")
    return _status(False, hint=_install_hint("cocoapods"))


CHECKS = {
    "git": check_git,
    "python": check_python,
    "rust": check_rust,
    "rust_target": check_rust_target,
    "flutter": check_flutter,
    "clang": check_clang,
    "llvm": check_llvm,
    "vcpkg": check_vcpkg,
    "msbuild": check_msbuild,
    "nuget": check_nuget,
    "dotnet": check_dotnet,
    "java": check_java,
    "android_ndk": check_android_ndk,
    "android_sdk": check_android_sdk,
    "xcode": check_xcode,
    "rpmbuild": check_rpmbuild,
    "appimage_builder": check_appimage_builder,
    "sccache": check_sccache,
    "imagemagick": check_imagemagick,
    "iconutil": check_iconutil,
    "potrace": check_potrace,
    "cmake": check_cmake,
    "ninja": check_ninja,
    "nasm": check_nasm,
    "pkgconfig": check_pkgconfig,
    "create_dmg": check_create_dmg,
    "cocoapods": check_cocoapods,
}

LABELS = {
    "git": "Git",
    "python": "Python 3",
    "rust": "Rust toolchain (rustc + cargo)",
    "rust_target": "Rust target (MSVC vs GNU)",
    "flutter": "Flutter SDK",
    "clang": "C/C++ compiler (MSVC / clang / gcc)",
    "llvm": "LLVM / libclang",
    "vcpkg": "vcpkg (native deps: ffmpeg, hwcodec)",
    "msbuild": "MSBuild (Visual Studio)",
    "nuget": "NuGet CLI (MSI / WiX packages)",
    "dotnet": ".NET SDK (WiX Toolset / MSI)",
    "java": "Java (JDK 17)",
    "android_ndk": "Android NDK",
    "android_sdk": "Android SDK",
    "xcode": "Xcode command-line tools",
    "rpmbuild": "rpmbuild (RPM packaging)",
    "appimage_builder": "appimage-builder (AppImage packaging)",
    "sccache": "sccache (Rust/C++ compilation cache)",
    "imagemagick": "ImageMagick (icon/logo branding)",
    "iconutil": "iconutil (macOS .icns generation)",
    "potrace": "potrace (PNG→SVG logo conversion)",
    "cmake": "cmake (vcpkg / native builds)",
    "ninja": "ninja (vcpkg/cmake build backend)",
    "nasm": "nasm (OpenSSL assembly)",
    "pkgconfig": "pkg-config (native library discovery)",
    "create_dmg": "create-dmg (macOS .dmg packaging)",
    "cocoapods": "CocoaPods (flutter build macos)",
}


def check_all():
    return {k: fn() for k, fn in CHECKS.items()}


def summary():
    all_status = check_all()
    out = []
    for k, st in all_status.items():
        out.append({"id": k, "label": LABELS.get(k, k), **st})
    return out


# ---------------------------------------------------------------------------
# per-OS install hints
# ---------------------------------------------------------------------------

def _install_hint(tool):
    os_name = _system()
    hints = {
        "git": {
            "Windows": "Install Git for Windows: https://git-scm.com/download/win",
            "Linux": "sudo apt install git   (or your distro's package manager)",
            "macOS": "xcode-select --install   (bundles git), or: brew install git",
        },
        "rust": {
            "Windows": "Install rustup: https://rustup.rs  then: rustup toolchain install 1.75",
            "Linux": "curl https://sh.rustup.rs -sSf | sh   then: rustup toolchain install 1.75",
            "macOS": "curl https://sh.rustup.rs -sSf | sh   then: rustup toolchain install 1.75",
        },
        "flutter": {
            "Windows": "Install Flutter 3.24.5: https://docs.flutter.dev/get-started/install/windows",
            "Linux": "Install Flutter 3.24.5: https://docs.flutter.dev/get-started/install/linux",
            "macOS": "Install Flutter 3.24.5: https://docs.flutter.dev/get-started/install/macos  (or: brew install --cask flutter)",
        },
        "clang": {
            "Windows": "Install Build Tools for Visual Studio (C++ workload) — provides MSVC cl.exe/link.exe. Click install next to MSBuild if offered.",
            "Linux": "sudo apt install clang cmake ninja-build pkg-config libgtk-3-dev",
            "macOS": "xcode-select --install",
        },
        "llvm": {
            "Windows": "Install LLVM 15: https://github.com/llvm/llvm-project/releases  and set LIBCLANG_PATH.",
            "Linux": "sudo apt install llvm-dev libclang-dev clang",
            "macOS": "brew install llvm@15",
        },
        "vcpkg": {
            "Windows": "git clone https://github.com/microsoft/vcpkg  then set VCPKG_ROOT. The builder checks out the pinned commit.",
            "Linux": "git clone https://github.com/microsoft/vcpkg  then set VCPKG_ROOT.",
            "macOS": "git clone https://github.com/microsoft/vcpkg  then set VCPKG_ROOT.",
        },
        "msbuild": {
            "Windows": "Click install to get Build Tools for Visual Studio (C++) — the command-line MSVC toolset (link.exe) + MSBuild, no full IDE.",
            "Linux": "N/A — MSI is Windows-only.",
            "macOS": "N/A — MSI is Windows-only.",
        },
        "java": {
            "Windows": "Install JDK 17: https://adoptium.net",
            "Linux": "sudo apt install openjdk-17-jdk",
            "macOS": "brew install openjdk@17",
        },
        "android_ndk": {
            "Windows": "Install Android Studio, add NDK r28c via SDK Manager, set ANDROID_NDK_HOME.",
            "Linux": "Click install — DVForge downloads NDK r28c into .toolchains/android_ndk.",
            "macOS": "Click install — DVForge downloads NDK r28c (darwin.dmg) into .toolchains/android_ndk.",
        },
        "android_sdk": {
            "Windows": "N/A — Android builds are not supported on Windows.",
            "Linux": "Click install — DVForge puts cmdline-tools + API 34 into .toolchains/android_sdk.",
            "macOS": "Click install — DVForge puts cmdline-tools + API 34 into .toolchains/android_sdk.",
        },
        "xcode": {
            "macOS": "xcode-select --install   then: brew install create-dmg",
        },
        "rpmbuild": {
            "Linux": "sudo apt install rpm  (or: sudo dnf install rpm-build)",
        },
        "appimage_builder": {
            "Linux": "Use a dedicated Python virtual environment for appimage-builder and quote 'setuptools_scm<10'. Legacy recipes also require apt-key; Debian 13 needs a compatible packaging container.",
        },
        "sccache": {
            "Windows": "cargo install sccache",
            "Linux": "cargo install sccache",
            "macOS": "cargo install sccache",
        },
        "imagemagick": {
            "Windows": "Install from the Toolchain panel (drops magick.exe into .toolchains/imagemagick). Or: choco install imagemagick",
            "Linux": "sudo apt install imagemagick",
            "macOS": "brew install imagemagick",
        },
        "iconutil": {
            "macOS": "Comes with Xcode command-line tools: xcode-select --install",
        },
        "potrace": {
            "Windows": "Optional and not used on Windows; DVForge uses the PNG logo fallback.",
            "Linux": "sudo apt install potrace",
            "macOS": "brew install potrace",
        },
        "nuget": {
            "Windows": "choco install nuget.commandline   "
                       "(then ensure nuget.org: nuget sources Add -Name nuget.org "
                       "-Source https://api.nuget.org/v3/index.json)",
            "Linux": "N/A — MSI is Windows-only.",
            "macOS": "N/A — MSI is Windows-only.",
        },
        "dotnet": {
            "Windows": "winget install Microsoft.DotNet.SDK.8   "
                       "or: https://dotnet.microsoft.com/download/dotnet/8.0  "
                       "(.NET 8+ SDK required for WiX Toolset 4 / MSI)",
            "Linux": "N/A — MSI is Windows-only.",
            "macOS": "N/A — MSI is Windows-only.",
        },
        "cmake": {
            "Windows": "winget install Kitware.CMake  or: https://cmake.org/download",
            "Linux": "sudo apt install cmake",
            "macOS": "brew install cmake",
        },
        "ninja": {
            "Windows": "winget install Ninja-build.Ninja  or: choco install ninja",
            "Linux": "sudo apt install ninja-build",
            "macOS": "brew install ninja",
        },
        "nasm": {
            "Windows": "winget install NASM.NASM  or choco install nasm --force, or the zip from https://www.nasm.us (Auto install unpacks it into .toolchains/nasm)",
            "Linux": "sudo apt install nasm",
            "macOS": "brew install nasm",
        },
        "pkgconfig": {
            "Windows": "choco install pkgconfiglite",
            "Linux": "sudo apt install pkg-config",
            "macOS": "brew install pkg-config",
        },
        "create_dmg": {
            "macOS": "brew install create-dmg",
        },
        "cocoapods": {
            "macOS": "brew install cocoapods  or: sudo gem install cocoapods",
        },
    }
    return hints.get(tool, {}).get(os_name, "")


if __name__ == "__main__":
    import json
    print(json.dumps(summary(), indent=2))
