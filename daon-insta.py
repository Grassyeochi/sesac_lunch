#!/usr/bin/env python3
"""daon_table_koreanfood 최신 게시물의 첫 사진을 Discord 웹후크로 보낸다. (Ubuntu용)

- 웹후크로는 성공 시 'YYYY-MM-DD 의 점심' 문구와 이미지만 보낸다 (성공/실패 알림 없음).
- 게시물 ID(shortcode)로 중복 발송을 막는다.
- 게시 시각 검사: 기준 시각 이전에 올라온 게시물은 보내지 않는다 (기본: 오늘 0시 KST).
- 실행 1회 = 시도 1회. 재시도는 사용자가 직접 다시 실행할 때만.
- 모든 과정을 logs/YYMMDD-N.txt 에 기록한다 (N = 그날 실행 순번, KST 기준).
- 종료 코드: 0 성공, 1 실패, 3 세션 만료 (세션을 직접 다시 만들어야 함).
"""
import fcntl
import itertools
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import instaloader
import requests
from dotenv import load_dotenv

KST = ZoneInfo("Asia/Seoul")
BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
STATE_DIR = BASE_DIR / "state"
STATE_FILE = STATE_DIR / "last_post.json"
LOCK_FILE = STATE_DIR / ".lock"

TARGET_USERNAME = "daon_table_koreanfood"
CANDIDATE_COUNT = 5   # 고정 게시물(최대 3개)을 걸러내기 위해 앞에서 몇 개를 볼지
HTTP_TIMEOUT = 30
EXIT_SESSION_EXPIRED = 3

log = logging.getLogger("daon")


class SessionExpired(Exception):
    """세션 파일이 없거나 더 이상 로그인 상태가 아님."""


# ───────────────────────── 로그 ─────────────────────────
def setup_logging() -> Path:
    """logs/YYMMDD-N.txt 를 새로 만들고 로거를 연결한다."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now(KST).strftime("%y%m%d")

    n = 1
    while True:
        path = LOG_DIR / f"{today}-{n}.txt"
        try:
            # O_EXCL: 동시에 실행돼도 같은 번호를 두 번 쓰지 않음
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
            break
        except FileExistsError:
            n += 1

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, KST).timetuple()  # 로그 시각 KST

    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)

    # 터미널에서 직접 실행할 때만 화면 출력 (cron 실행 시에는 로그 파일에만 기록)
    if sys.stdout is not None and sys.stdout.isatty():
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)

    log.setLevel(logging.INFO)
    return path


# ───────────────────────── 상태 / 잠금 ─────────────────────────
def acquire_lock():
    """Linux 파일 잠금. 이미 다른 실행이 잡고 있으면 None."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(LOCK_FILE, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f  # 프로세스가 끝나면 잠금 자동 해제


def load_state() -> dict | None:
    if not STATE_FILE.exists():
        return None
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log.warning("상태 파일을 읽지 못함 (없는 것으로 간주): %s", e)
        return None


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


# ───────────────────────── Instagram ─────────────────────────
def make_loader() -> instaloader.Instaloader:
    L = instaloader.Instaloader(
        quiet=True,
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        save_metadata=False,
        compress_json=False,
        max_connection_attempts=1,
    )
    ig_user = os.environ.get("IG_SESSION_USER")
    if not ig_user:
        raise RuntimeError(".env 에 IG_SESSION_USER 가 없습니다")
    session_file = os.environ.get("IG_SESSION_FILE") or None

    log.info("세션 로드: 계정=%s, 파일=%s", ig_user, session_file or "(기본 경로)")
    try:
        L.load_session_from_file(ig_user, session_file)
    except FileNotFoundError as e:
        raise SessionExpired(f"세션 파일 없음: {e}") from e

    who = L.test_login()
    if not who:
        raise SessionExpired("Instagram 세션이 로그인 상태가 아님 (만료 또는 무효화)")
    log.info("로그인 확인: %s", who)
    return L


def fresh_since(now: datetime) -> datetime:
    """이 시각 이후에 올라온 게시물만 '오늘 점심'으로 인정한다.

    기본: 오늘 0시 (KST).
    .env 의 FRESH_PREV_DAY_HOUR=H 를 주면: 전날 H시 (KST). 전날 밤에 메뉴를 올리는 경우용.
    """
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    raw = os.environ.get("FRESH_PREV_DAY_HOUR", "").strip()
    if not raw:
        return today0
    hour = int(raw)
    if not 0 <= hour <= 23:
        raise RuntimeError(f"FRESH_PREV_DAY_HOUR 는 0~23 이어야 합니다: {raw}")
    return today0 - timedelta(days=1) + timedelta(hours=hour)


def get_latest_post(L: instaloader.Instaloader):
    profile = instaloader.Profile.from_username(L.context, TARGET_USERNAME)
    log.info("프로필 조회: @%s (게시물 %d개)", profile.username, profile.mediacount)

    posts = list(itertools.islice(profile.get_posts(), CANDIDATE_COUNT))
    if not posts:
        return None

    for p in posts:
        log.info("  후보 %s | %s UTC | %s | pinned=%s",
                 p.shortcode, p.date_utc.isoformat(), p.typename, getattr(p, "is_pinned", "?"))

    latest = max(posts, key=lambda p: p.date_utc)
    log.info("최신 게시물 선택: %s", latest.shortcode)
    return latest


def first_image_url(post) -> str:
    """캐러셀이면 첫 항목, 동영상이면 썸네일 URL."""
    if post.typename == "GraphSidecar":
        node = next(post.get_sidecar_nodes())
        log.info("캐러셀 게시물 → 첫 항목 사용 (video=%s)", node.is_video)
        return node.display_url
    if post.is_video:
        log.info("동영상 게시물 → 썸네일 사용")
    return post.url


def download_image(url: str) -> bytes:
    log.info("이미지 다운로드 시작")
    r = requests.get(url, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    ctype = r.headers.get("Content-Type", "")
    if not ctype.startswith("image/"):
        raise RuntimeError(f"이미지가 아닌 응답: {ctype}")
    log.info("이미지 다운로드 완료: %d bytes (%s)", len(r.content), ctype)
    return r.content


# ───────────────────────── Discord ─────────────────────────
def send_image(webhook: str, image: bytes, filename: str) -> None:
    """'YYYY-MM-DD 의 점심' 문구와 함께 이미지를 보낸다. (날짜 = 발송일, KST)"""
    content = f"{datetime.now(KST):%Y-%m-%d} 의 점심"
    log.info("Discord 발송 시작: %s (문구: %s)", filename, content)
    r = requests.post(
        webhook,
        params={"wait": "true"},
        data={"payload_json": json.dumps({"content": content}, ensure_ascii=False)},
        files={"files[0]": (filename, image, "image/jpeg")},
        timeout=HTTP_TIMEOUT,
    )
    if not r.ok:
        raise RuntimeError(f"Discord 발송 실패: HTTP {r.status_code} {r.text[:200]}")
    log.info("Discord 발송 완료: HTTP %d, message_id=%s", r.status_code, r.json().get("id"))


# ───────────────────────── 실행 ─────────────────────────
def run(webhook: str) -> str:
    L = make_loader()
    post = get_latest_post(L)
    if post is None:
        log.info("게시물 없음")
        return "no_post"

    state = load_state()
    if state:
        log.info("저장된 마지막 게시물: %s (발송 %s)", state.get("shortcode"), state.get("sent_at"))
    else:
        log.info("저장된 게시물 없음 (첫 실행)")

    if state and state.get("shortcode") == post.shortcode:
        log.info("게시물 ID 동일 (%s) → 발송하지 않음", post.shortcode)
        return "unchanged"

    posted_kst = post.date_utc.replace(tzinfo=timezone.utc).astimezone(KST)
    since = fresh_since(datetime.now(KST))
    log.info("게시 시각 검사: 게시 %s / 기준 %s 이후",
             f"{posted_kst:%Y-%m-%d %H:%M}", f"{since:%Y-%m-%d %H:%M}")
    if posted_kst < since:
        log.info("기준보다 오래된 게시물 (%s) → 발송하지 않음", post.shortcode)
        return "stale"

    log.info("새 게시물: %s", post.shortcode)
    image = download_image(first_image_url(post))
    send_image(webhook, image, f"{post.shortcode}.jpg")

    save_state({
        "shortcode": post.shortcode,
        "posted_at_utc": post.date_utc.replace(tzinfo=timezone.utc).isoformat(),
        "sent_at": datetime.now(KST).isoformat(timespec="seconds"),
    })
    log.info("상태 저장 완료: %s", post.shortcode)
    return "sent"


def main() -> int:
    log_path = setup_logging()
    log.info("===== 실행 시작 (로그 파일: %s) =====", log_path.name)

    lock = acquire_lock()
    if lock is None:
        log.warning("다른 실행이 진행 중 → 종료")
        return 1

    try:
        load_dotenv(BASE_DIR / ".env")
        webhook = os.environ.get("DISCORD_WEBHOOK_URL")
        if not webhook:
            raise RuntimeError(".env 에 DISCORD_WEBHOOK_URL 이 없습니다")

        result = run(webhook)
        log.info("===== 성공 종료: %s =====", result)
        return 0
    except (SessionExpired, instaloader.exceptions.LoginRequiredException) as e:
        log.error("===== 실패 종료: SESSION_EXPIRED: %s =====", e)
        log.error("세션 갱신 필요: instaloader 세션 파일을 다시 만들어야 함")
        return EXIT_SESSION_EXPIRED
    except Exception as e:
        log.exception("===== 실패 종료: %s: %s =====", type(e).__name__, e)
        return 1


if __name__ == "__main__":
    sys.exit(main())

