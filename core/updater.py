"""
core/updater.py — GitHub Releases 자동 업데이트 (앱 · 데이터 2채널)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
설계: docs 없음 — 이 헤더가 설계도. 형제 프로젝트 KS-Works-Utility는 Electron이라
electron-updater를 쓰지만, 이 앱은 PySide6라 같은 일을 파이썬으로 한다.

**2채널인 이유** — 코드와 데이터의 변경 빈도가 10배 이상 다르다:
    앱   채널: 태그 `v1.0.0`        · zip 93MB  · 코드 수정마다(잦음)
    데이터 채널: 태그 `data-2026.07` · zip 131MB · 사전 갱신 시(반기~월간)
  한 덩어리로 묶으면 코드 한 줄 고칠 때마다 223MB를 재배포하게 된다.

**설치 위치**(datapaths 규칙과 일치):
    앱   → EXE 폴더를 통째로 교체해야 하므로 **헬퍼 배치 파일**이 앱 종료 후 수행.
    데이터 → `user_dir()/data` 에 풀어 넣기만 하면 된다. datapaths.data_dir()의
             탐색 1순위라 다음 실행부터 자동으로 새 데이터가 쓰인다. **앱 재시작만 필요.**

  ⚠ 데이터 채널이 앱 채널보다 훨씬 안전하다(실행 중인 파일을 안 건드림).
    그래서 데이터는 앱 안에서 바로 적용하고, 앱 교체만 헬퍼로 미룬다.

규율:
  · GUI-agnostic — PySide6 import 금지. 진행률은 콜백으로 넘긴다(UI가 감싼다).
  · graceful — 네트워크 없음/저장소 없음/권한 없음 전부 조용히 실패(앱 동작 불변).
  · **자동 설치는 하지 않는다** — 확인은 자동, 적용은 사용자가 누를 때만.
    출판 교정 도중 앱이 멋대로 재시작되면 작업이 날아간다.
"""

import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

_API = "https://api.github.com/repos/{owner}/{repo}/releases"
_TIMEOUT = 10.0
_UA = {"User-Agent": "KS-Proof-Reader-Updater"}

APP_CHANNEL = "app"
DATA_CHANNEL = "data"


# ══════════════════════════════════════════════════════
# ▌버전 비교
# ══════════════════════════════════════════════════════

def _parse_app(v: str) -> tuple:
    """'1.2.3' → (1,2,3). 비교 불가 조각은 0으로."""
    out = []
    for part in str(v or "").strip().lstrip("v").split(".")[:3]:
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits) if digits else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out)


def _parse_data(v: str) -> tuple:
    """'2026.07' → (2026,7)."""
    out = []
    for part in str(v or "").strip().replace("data-", "").split(".")[:2]:
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits) if digits else 0)
    while len(out) < 2:
        out.append(0)
    return tuple(out)


def is_newer(channel: str, remote: str, local: str) -> bool:
    f = _parse_data if channel == DATA_CHANNEL else _parse_app
    return f(remote) > f(local)


# ══════════════════════════════════════════════════════
# ▌릴리스 조회
# ══════════════════════════════════════════════════════

def _get_json(url: str):
    try:
        req = urllib.request.Request(url, headers=_UA)
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=ctx) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return None


def _current(channel: str) -> str:
    if channel == DATA_CHANNEL:
        try:
            from nikl_dict import data_version
            v = data_version()
            if v:
                return v
        except Exception:
            pass
        try:
            from version import DATA_VERSION
            return DATA_VERSION
        except Exception:
            return "0000.00"
    try:
        from version import APP_VERSION
        return APP_VERSION
    except Exception:
        return "0.0.0"


def check(channel: str) -> Optional[dict]:
    """해당 채널에 더 새로운 릴리스가 있으면 정보를, 없으면 None.

    반환: {"version", "tag", "url"(zip 자산), "size", "notes", "current"}
    """
    try:
        from version import GITHUB_OWNER, GITHUB_REPO
    except Exception:
        return None
    data = _get_json(_API.format(owner=GITHUB_OWNER, repo=GITHUB_REPO) + "?per_page=30")
    if not isinstance(data, list):
        return None       # 저장소 없음/비공개/네트워크 오류 → 조용히 비활성

    prefix = "data-" if channel == DATA_CHANNEL else "v"
    cur = _current(channel)
    best = None
    for rel in data:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name", ""))
        if not tag.startswith(prefix):
            continue
        # 'v1.0.0' vs 'data-2026.07' — 접두사가 겹치지 않게 data를 먼저 걸러낸다.
        if channel == APP_CHANNEL and tag.startswith("data-"):
            continue
        ver = tag[len(prefix):]
        if not is_newer(channel, ver, cur):
            continue
        asset = _pick_asset(rel, channel)
        if not asset:
            continue
        cand = {"version": ver, "tag": tag, "url": asset["browser_download_url"],
                "size": asset.get("size", 0), "notes": rel.get("body", "") or "",
                "current": cur}
        if best is None or is_newer(channel, ver, best["version"]):
            best = cand
    return best


def _pick_asset(rel: dict, channel: str):
    """채널에 맞는 zip 자산 선택. 앱은 '-app.zip'(없으면 '-full.zip')."""
    assets = [a for a in (rel.get("assets") or [])
              if str(a.get("name", "")).lower().endswith(".zip")]
    if not assets:
        return None
    if channel == DATA_CHANNEL:
        for a in assets:
            if "data-" in a["name"]:
                return a
        return None
    for key in ("-app.zip", "-full.zip"):
        for a in assets:
            if a["name"].lower().endswith(key):
                return a
    return assets[0]


# ══════════════════════════════════════════════════════
# ▌다운로드
# ══════════════════════════════════════════════════════

def download(info: dict, progress: Optional[Callable[[int, int], None]] = None,
             stop_event=None) -> Optional[Path]:
    """zip을 임시 폴더로 내려받는다. 취소/실패 시 None(부분 파일은 지운다)."""
    try:
        req = urllib.request.Request(info["url"], headers=_UA)
        ctx = ssl.create_default_context()
        tmp = Path(tempfile.mkdtemp(prefix="ksproof-upd-")) / "package.zip"
        with urllib.request.urlopen(req, timeout=_TIMEOUT * 3, context=ctx) as r:
            total = int(r.headers.get("Content-Length") or info.get("size") or 0)
            done = 0
            with open(tmp, "wb") as f:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("취소됨")
                    chunk = r.read(1 << 20)      # 1MB
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
        # 온전한 zip인지 확인 — 끊긴 다운로드를 설치하면 앱이 망가진다.
        with zipfile.ZipFile(tmp) as z:
            if z.testzip() is not None:
                raise zipfile.BadZipFile("손상된 zip")
        return tmp
    except Exception:
        try:
            shutil.rmtree(tmp.parent, ignore_errors=True)   # noqa: F821
        except Exception:
            pass
        return None


# ══════════════════════════════════════════════════════
# ▌설치
# ══════════════════════════════════════════════════════

def discard_download(zip_path) -> None:
    """`download()`가 만든 임시 폴더(ksproof-upd-*)를 지운다 — 설치가 끝났거나,
    사용자가 설치를 미뤄(UpdateDialog '나중에'·창 닫기) 더는 쓰지 않을 때.

    ⚠ 미룬 다운로드를 남겨 두면 안내가 뜰 때마다(실행당 1회) 앱 120MB·데이터 138MB가
      %TEMP%에 한 벌씩 쌓인다 — 다음 실행은 어차피 새로 받는다.

    ⚠ **우리가 만든 폴더일 때만** 지운다(이름 접두사 + %TEMP% 바로 아래). 호출자가
      다른 곳의 zip을 넘겼다면 손대지 않는다 — 업데이터가 %TEMP%를 통째로 지운 사고
      (_HELPER 주석)와 같은 부류를 다시 만들지 않기 위함이다.
    """
    try:
        d = Path(zip_path).resolve().parent
        if (d.name.startswith("ksproof-upd-")
                and d.parent == Path(tempfile.gettempdir()).resolve()):
            shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def install_data(zip_path: Path, logger: Optional[Callable[[str], None]] = None,
                 dest: Optional[Path] = None) -> bool:
    """데이터 패키지를 user_dir()/data 에 설치한다. 앱 재시작만 필요(교체 아님).

    임시 폴더에 먼저 풀고 검증한 뒤 교체한다 — 도중에 실패해도 기존 데이터가 남는다.

    ⚠ 개발 환경에서는 `dest`를 명시하지 않으면 **거부**한다. 개발 PC에서 user_dir()은
      레포 루트라, 그냥 두면 레포의 data/(우리말샘 export 1.8GB·캐시·백업 포함)를
      배포용 data로 통째로 덮어쓴다. dest는 테스트용 탈출구다.
    """
    log = logger or (lambda *_: None)
    try:
        from datapaths import user_dir, is_frozen
        if dest is None:
            if not is_frozen():
                log("  ✗ 개발 환경에서는 데이터 자동 설치를 수행하지 않습니다"
                    "(레포 data/ 손상 방지). 테스트하려면 dest를 지정하세요.")
                return False
            dest = user_dir() / "data"
        dest = Path(dest)
        staging = dest.parent / "data.new"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(zip_path) as z:
                z.extractall(staging)
        finally:
            discard_download(zip_path)      # 풀었으면 zip은 필요 없다
        # 최소 무결성 — stdict.db가 있고 열리는가.
        db = staging / "stdict.db"
        if not db.exists():
            log("  ✗ 데이터 패키지에 stdict.db가 없습니다 — 설치 취소")
            shutil.rmtree(staging, ignore_errors=True)
            return False
        import sqlite3
        c = sqlite3.connect(str(db))
        n = c.execute("SELECT COUNT(*) FROM words").fetchone()[0]
        tabs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        c.close()
        if n < 100_000 or "norm_map" not in tabs:
            log(f"  ✗ 데이터 무결성 실패(단어 {n:,} · 테이블 {sorted(tabs)}) — 설치 취소")
            shutil.rmtree(staging, ignore_errors=True)
            return False
        # ★검증을 마쳤다는 표식 — 지금 못 바꾸면 다음 시작 때 `datapaths.apply_pending_data`가
        #   이 표식이 있는 대기본만 제자리로 옮긴다(표식이 없으면 끊긴 미완성본으로 보고 버린다).
        from datapaths import _PENDING_READY
        (staging / _PENDING_READY).write_text("ok", encoding="ascii")
        old = dest.parent / "data.old"
        shutil.rmtree(old, ignore_errors=True)
        try:
            if dest.exists():
                dest.rename(old)
            try:
                staging.rename(dest)
            except OSError:
                if old.exists() and not dest.exists():
                    old.rename(dest)            # 되돌림 — 지금 쓰는 사전을 잃지 않는다
                raise
        except OSError:
            # ★실행 중인 앱이 사전을 열어 두고 있어 폴더를 못 바꾼다(두 번째 업데이트부터
            #   언제나 그렇다 — `datapaths.apply_pending_data` 주석). 실패가 아니다: 검증된
            #   대기본을 남겨 두면 다음 시작 때 사전을 열기 **전에** 교체된다.
            log(f"  ✔ 데이터 설치 준비 완료({n:,} 단어) — 앱을 다시 시작하면 적용됩니다.")
            return True
        try:
            (dest / _PENDING_READY).unlink()
        except OSError:
            pass
        shutil.rmtree(old, ignore_errors=True)
        log(f"  ✔ 데이터 설치 완료({n:,} 단어) — 앱을 다시 시작하면 적용됩니다.")
        return True
    except Exception as e:
        log(f"  ✗ 데이터 설치 실패: {e}")
        return False


# 앱 교체 헬퍼 배치 — 앱 종료를 기다렸다가 폴더를 갈아 끼우고 재실행한다.
#   (실행 중인 EXE는 자기 자신을 덮어쓸 수 없어 외부 프로세스가 필요하다)
#
# ⚠ **창 없이(CREATE_NO_WINDOW) 돌린다** — 예전엔 CREATE_NEW_CONSOLE이라 재시작할 때
#   시커먼 cmd 창이 떴다(사용자 보고 2026-07-23). 그래서 두 가지가 따라온다:
#   ① 화면에 아무것도 못 띄우므로 안내 echo는 무의미하다(제거).
#   ② `timeout`은 stdin이 콘솔이 아니면 "Input redirection is not supported"로
#      **즉시 실패**한다 → 대기를 `ping`으로 바꿨다(콘솔 입력이 필요 없다).
#      timeout이 실패하면 goto wait 루프가 CPU를 태우며 폭주하므로 그냥 두면 안 된다.
# ⚠ 배치 본문은 **ASCII만** 쓴다. cmd는 .bat을 OEM 코드페이지(한국어 Windows=949)로
#   읽는데 이 파일은 UTF-8로 저장되므로, 한글 주석을 넣으면 깨진 바이트가 섞인다.
#   (예전엔 chcp 65001로 버텼지만 창이 없으면 그마저 의미가 없다.)
# ⚠⚠ 마지막 `rmdir`의 대상 `{tmp}`는 **이 업데이트 전용 작업 폴더**여야 한다
#   (`install_app`의 `work`). 예전엔 `staging.parent`를 넘겼는데 그게 곧 `%TEMP%`
#   자체라, 인앱 업데이트를 할 때마다 **사용자의 임시 폴더 전체**(다른 프로그램의
#   임시·복구 파일 포함)를 재귀 삭제했다(2026-10-16 감사에서 발견). `{tmp}`에는
#   `tempfile.mkdtemp()`가 만든 폴더 말고는 절대 넘기지 말 것.
_HELPER = r"""@echo off
rem KS-AI Editor updater helper: wait for the app to exit, swap the folder, relaunch.
:wait
tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul
if not errorlevel 1 (
    ping -n 2 127.0.0.1 >nul
    goto wait
)
robocopy "{src}" "{dst}" /E /MOVE /NFL /NDL /NJH /NJS /NC /NS >nul
start "" "{exe}"
rmdir /S /Q "{tmp}" 2>nul
"""

_ARP_ROOT = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
_ARP_MARK = "arp_synced_version.txt"      # user_dir() 안 — 마지막으로 맞춘 앱 버전


def sync_arp_registration() -> str:
    """앱이 **이 버전으로 처음 뜰 때 한 번**, Windows 등록 정보(설정 > 설치된 앱 ·
    제어판 '프로그램 및 기능')를 실행 중인 버전에 맞춘다 — 버전·이름·날짜.

    ⚠ 인앱 업데이트는 robocopy로 **폴더만** 갈아 끼운다. 등록 정보는 Inno 설치
      관리자만 쓰므로, 그냥 두면 옛 버전(실측 2026-07-23: 실제 1.0.5인데 1.0.4)과
      **최초 설치일**(2026-12-06 사용자 지적: 1.9.9인데 2026-07-23)이 계속 남는다.
      사용자가 버전·갱신일을 확인하는 곳이라 거짓말을 하게 둘 수 없다.

    왜 업데이트 헬퍼가 아니라 **새 버전의 첫 실행**인가: 헬퍼 배치는 **옛 버전**이
      만든다. 헬퍼에 넣으면 고친 내용이 한 번 더 업데이트한 뒤에야 듣고(1.9.9 →
      1.10.0은 1.9.9의 헬퍼가 한다), 이미 깔린 판의 결함은 영원히 못 고친다. 첫 실행
      시점은 업데이트 직후(헬퍼가 곧바로 재실행한다)이고, Inno 설치 직후의 첫 실행에서
      쓰는 값도 Inno가 쓴 값과 같다.

    값:
      · `DisplayVersion` = APP_VERSION
      · `DisplayName`의 **버전꼴 토큰**("KS-AI Editor 1.0.4"의 1.0.4) — 이름 형식을
        가정하지 않는다(없으면 그대로). 등록된 옛 값을 '실행 중 버전'으로 찾아 바꾸면
        안 된다 — 둘이 어긋나 있는 것이 바로 고치려는 증상이다.
      · `InstallDate` = 오늘(Inno와 같은 `YYYYMMDD` 문자열) — 설정 > 설치된 앱의 날짜.

    ⚠ AppId(GUID)를 여기 하드코딩하지 않는다 — .iss와 이중 관리가 되고, 어긋나면
      조용히 엉뚱한 키를 만든다. **설치 경로로 우리 키를 찾고**, 못 찾으면(zip 설치·
      개발 환경) 아무것도 쓰지 않는다(=기능 없음, 사고 없음). 표지(`_ARP_MARK`)는
      실제로 맞췄을 때만 남긴다 — 다음 실행부터는 파일 하나 읽고 끝난다.

    반환: 진단용 한 단어("synced" · "done" · "dev" · "no-key" · "error: …").
      어떤 실패도 앱 시작을 막지 않는다.
    """
    try:
        from datapaths import app_dir, is_frozen, user_dir
        if not is_frozen():
            return "dev"
        from version import APP_VERSION
        mark = user_dir() / _ARP_MARK
        try:
            if mark.read_text(encoding="utf-8").strip() == APP_VERSION:
                return "done"
        except OSError:
            pass
        import re
        import time
        import winreg
        here = str(app_dir()).rstrip("\/").lower()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _ARP_ROOT) as root:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(root, i)
                except OSError:
                    return "no-key"
                i += 1
                try:
                    with winreg.OpenKey(root, name) as sub:
                        loc = winreg.QueryValueEx(sub, "InstallLocation")[0]
                except OSError:
                    continue
                if str(loc).rstrip("\/").lower() == here:
                    break
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{_ARP_ROOT}\{name}", 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
            winreg.SetValueEx(key, "InstallDate", 0, winreg.REG_SZ, time.strftime("%Y%m%d"))
            try:
                disp = winreg.QueryValueEx(key, "DisplayName")[0]
            except OSError:
                disp = ""
            if disp:
                fixed = re.sub(r"\d+\.\d+(?:\.\d+)*", APP_VERSION, disp, count=1)
                if fixed != disp:
                    winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, fixed)
        try:
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(APP_VERSION, encoding="utf-8")
        except OSError:
            pass        # 표지를 못 남기면 다음 실행에 한 번 더 맞출 뿐이다
        return "synced"
    except Exception as e:
        return f"error: {e}"     # 레지스트리 접근 실패는 앱 시작을 막을 사유가 아니다


def install_app(zip_path: Path, logger: Optional[Callable[[str], None]] = None) -> bool:
    """앱 패키지를 설치한다 — 압축을 풀고 **헬퍼가 앱 종료 후** 폴더를 교체·재실행.

    호출 측은 True를 받으면 곧바로 앱을 종료해야 한다(헬퍼가 기다리고 있다).
    ⚠ 데이터 폴더는 건드리지 않는다(app.zip에 data/가 없고, /MOVE는 원본에 있는 것만 옮긴다).

    Windows 등록 정보(버전·날짜)는 여기서 쓰지 않는다 — 새 버전이 처음 뜰 때
    `sync_arp_registration`이 맞춘다.
    """
    log = logger or (lambda *_: None)
    try:
        from datapaths import app_dir, is_frozen
        if not is_frozen():
            log("  ✗ 개발 환경에서는 앱 자동 업데이트를 수행하지 않습니다.")
            return False
        dst = app_dir()
        # ★이 업데이트 **전용** 작업 폴더 — 패키지(pkg/)와 헬퍼 배치가 여기 들어가고,
        #   헬퍼가 마지막에 지우는 것도 이 폴더뿐이다(_HELPER의 ⚠⚠ 주석 — 예전엔
        #   staging.parent = %TEMP% 전체를 지웠다).
        work = Path(tempfile.mkdtemp(prefix="ksproof-app-"))
        staging = work / "pkg"
        try:
            with zipfile.ZipFile(zip_path) as z:
                z.extractall(staging)
        finally:
            discard_download(zip_path)      # 풀었으면 zip은 필요 없다
        exe = dst / f"{Path(sys.executable).name}"
        if not (staging / exe.name).exists():
            log("  ✗ 앱 패키지에 실행 파일이 없습니다 — 설치 취소")
            shutil.rmtree(work, ignore_errors=True)
            return False
        bat = work / "ks_update.bat"
        bat.write_text(_HELPER.format(pid=os.getpid(), src=str(staging), dst=str(dst),
                                      exe=str(exe), tmp=str(work)),
                       encoding="utf-8")
        # CREATE_NO_WINDOW — 콘솔은 생기되 화면에 보이지 않는다(HWP 브리지 워커와 동일
        #   방식). ⚠ stdin을 리디렉션하지 말 것: 콘솔 핸들이 끊기면 배치 안의 명령이
        #   입력 리디렉션 오류로 실패한다. 부모가 죽어도 자식은 살아남는다(잡 오브젝트 없음).
        subprocess.Popen(["cmd", "/c", str(bat)],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        log("  ✔ 업데이트 준비 완료 — 앱을 종료하면 자동으로 교체 후 재시작됩니다.")
        return True
    except Exception as e:
        log(f"  ✗ 앱 업데이트 실패: {e}")
        return False


def check_all() -> dict:
    """두 채널을 한 번에 확인 — {"app": info|None, "data": info|None}."""
    return {APP_CHANNEL: check(APP_CHANNEL), DATA_CHANNEL: check(DATA_CHANNEL)}


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8")   # type: ignore[union-attr]
        except Exception:
            pass
    print("현재 버전:")
    print(f"   앱     {_current(APP_CHANNEL)}")
    print(f"   데이터  {_current(DATA_CHANNEL)}")
    print("\n릴리스 확인:")
    for ch, info in check_all().items():
        print(f"   {ch:5} → {info if info else '최신(또는 저장소/네트워크 없음)'}")
