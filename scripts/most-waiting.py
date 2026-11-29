#!/usr/bin/env python3
"""
most_waiting.py — игроки Global Demonlist по убыванию числа рекордов со статусом waiting.

За ОДИН проход по всем user_id считаются сразу 5 диапазонов placement:
    top1+, top1-150, top1-300, top150-300, top301+
На каждый диапазон пишется свой txt-файл: <out>_<диапазон><suffix>.txt
Отдельный файл <out>_cloud-links<suffix>.txt: рекорды, где ссылка ведёт на Google Drive,
Яндекс Диск или MEGA (работает всегда, не зависит от --check-videos).
С --check-videos ещё файл <out>_dead-videos<suffix>.txt: все рекорды, у которых видео
удалено или недоступно ([УДАЛЕНО], [ПРИВАТНОЕ], HTTP-код). Не включаются [?] и рекорды без ссылки.
Плюс отдельный файл <out>_suspended<suffix>.txt: игроки, у которых
НЕТ ни одного accepted-рекорда, а все waiting-рекорды — только в топ-150.

Примеры:
    python most_waiting.py
    python most_waiting.py --min-count 10
    python most_waiting.py --start 1000 --end 2000   # быстрая проверка: только id 1000..2000

Таблица лидеров не используется: user_id перебираются подряд (1, 2, 3, ...),
для каждого вызывается user/record/list. Перебор заканчивается, когда подряд
встретилось --stop-after (100) id без игрока/рекордов, но не раньше --min-scan (50000).

С --check-videos у каждой ссылки в итоговых файлах проверяется, доступно ли видео:
    [OK] доступно, [УДАЛЕНО] не найдено, [ПРИВАТНОЕ] закрыто/встраивание отключено,
    [?] проверить не удалось. Надёжно работает для YouTube (через oEmbed, без ключа);
    для остальных сайтов успех = [OK], а при ошибке пишется просто HTTP-код, например [404].

Только стандартная библиотека.
"""
import argparse
import http.client
import re
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# ───────────── НАСТРОЙКИ ─────────────
BASE_URL = "https://api.demonlist.org"
RECORDS_ENDPOINT = "user/record/list"
USER_ENDPOINT = "user/get"
PAGE_LIMIT = 50          # максимум у user/record/list
API_TOKEN = ""           # если нужна авторизация: "Bearer ..."
STATUS = "waiting"       # единственный нужный статус

# диапазоны placement: (нижняя граница, верхняя граница включительно или None = без ограничения)
RANGES = [
    (1, None),
    (1, 150),
    (1, 300),
    (150, 300),
    (301, None),
]
ONLY_TOP_LIMIT = 150     # для отдельного файла «нет accepted, waiting только в топ-150»
ONLY_TOP_LABEL = "suspended"
CLOUD_LABEL = "cloud-links"  # рекорды со ссылкой на Google Drive / Яндекс Диск / MEGA
DEAD_LABEL = "dead-videos"   # все рекорды с удалённым/недоступным видео (нужен --check-videos)
# ─────────────────────────────────────


def range_label(lo, hi):
    return f"top{lo}+" if hi is None else f"top{lo}-{hi}"


class NoSuchUser(Exception):
    """API ответил 400/404 — такого игрока нет."""


class RateLimited(RuntimeError):
    """API ответил 429 (слишком много запросов) на всех попытках."""


def http_get(path, params=None, retries=5):
    url = f"{BASE_URL.rstrip('/')}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": "most-waiting/3.0", "Accept": "application/json"}
    if API_TOKEN:
        headers["Authorization"] = API_TOKEN
    last = None
    limited = False
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                raise NoSuchUser(url) from None
            last = f"HTTP {e.code}"
            if e.code == 429:
                limited = True
                ra = e.headers.get("Retry-After", "")
                # сервер сам говорит, сколько ждать; если нет — ждём всё дольше
                wait = int(ra) if ra.isdigit() else 5 * (attempt + 1)
                time.sleep(min(wait, 60))
            else:
                limited = False
                time.sleep(1.5 * (attempt + 1))    # 5xx — подождать и повторить
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as e:
            last = str(e)
            time.sleep(1.5 * (attempt + 1))
    if limited:
        raise RateLimited(f"{last} для {url}")
    raise RuntimeError(f"{last} для {url}")


def in_range(placement, lo, hi):
    return placement is not None and placement >= lo and (hi is None or placement <= hi)


def scan_user(uid):
    """
    Возвращает (exists, waiting):
      exists   — у id есть игрок с рекордами (для условия остановки),
      waiting  — ВСЕ его рекорды со статусом waiting (по диапазонам делим потом),
      accepted — сколько у него рекордов со статусом accepted.
    """
    waiting = []
    accepted = 0
    offset = 0
    total = 0
    while True:
        try:
            resp = http_get(RECORDS_ENDPOINT, {"user_id": uid, "limit": PAGE_LIMIT, "offset": offset})
        except NoSuchUser:
            return False, [], 0
        data = resp.get("data") or {}
        records = data.get("records") or []
        total = data.get("total_count", total) or 0
        for rec in records:
            if rec.get("status") == "accepted":
                accepted += 1
                continue
            if rec.get("status") != STATUS:
                continue
            lvl = rec.get("level") or {}
            if lvl.get("placement") is not None:
                waiting.append({
                    "record_id": rec.get("id"),
                    "level": lvl.get("name"),
                    "placement": lvl.get("placement"),
                    "percent": rec.get("percent"),
                    "video_url": rec.get("video_url"),
                })
        offset += PAGE_LIMIT
        if not records or offset >= total:
            break
    waiting.sort(key=lambda r: r["placement"])
    return total > 0, waiting, accepted


YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
            "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com"}
VIDEO_TAGS = {"ok": "[OK]", "deleted": "[УДАЛЕНО]", "private": "[ПРИВАТНОЕ]", "unknown": "[?]"}


def _status_of(url, headers, retries=3):
    """HTTP-статус запроса или None, если так и не удалось получить ответ."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            return e.code
        except ValueError:                 # битая ссылка («unknown url type» и т.п.)
            return None
        except (OSError, http.client.HTTPException):   # URLError, таймаут, RemoteDisconnected, обрыв и т.п.
            time.sleep(2 * (attempt + 1))
    return None


def check_video(url):
    """Обёртка: проверка видео никогда не должна ронять весь прогон."""
    try:
        return _check_video(url)
    except Exception:
        return "unknown"


def _check_video(url):
    """Возвращает 'ok' | 'deleted' | 'private' | 'unknown' | 'nolink' | HTTP-код строкой (не YouTube)."""
    if not url:
        return "nolink"
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return "unknown"
    headers = {"User-Agent": "Mozilla/5.0 (most-waiting video check)", "Accept": "*/*"}
    if host in YT_HOSTS:
        api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
        code = _status_of(api, headers)
        if code == 200:
            return "ok"
        if code == 404:
            return "deleted"
        if code in (401, 403):
            return "private"          # приватное, либо автор запретил встраивание
        return "unknown"
    # не YouTube: успех (2xx/3xx) = OK, при ошибке возвращаем сам HTTP-код числом
    code = _status_of(url, headers)
    if code is None:
        return "unknown"
    if 200 <= code < 400:
        return "ok"
    return str(code)


CLOUD_HOST_RE = re.compile(
    r"(^|\.)("
    r"drive\.google\.com|docs\.google\.com|drive\.usercontent\.google\.com|"   # Google Drive
    r"disk\.yandex\.[a-z.]+|disk\.360\.yandex\.[a-z.]+|yadi\.sk|"              # Яндекс Диск
    r"mega\.nz|mega\.io|mega\.co\.nz"                                           # MEGA
    r")$")


def is_cloud_link(url):
    if not url:
        return False
    try:
        host = (urllib.parse.urlparse(url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return bool(CLOUD_HOST_RE.search(host))


def fetch_username(uid):
    try:
        resp = http_get(USER_ENDPOINT, {"user_id": uid})
        d = resp.get("data") or {}
        if isinstance(d.get("user"), dict):
            d = d["user"]
        return d.get("username") or d.get("name") or f"id {uid}"
    except Exception:
        return f"id {uid}"


def main():
    ap = argparse.ArgumentParser(description="Игроки по убыванию числа рекордов в статусе waiting")
    ap.add_argument("--base-url", help="база API, если отличается от https://api.demonlist.org")
    ap.add_argument("--min-scan", type=int, default=50000, help="не останавливаться раньше этого id (50000)")
    ap.add_argument("--stop-after", type=int, default=100, help="сколько пустых id подряд = конец (100)")
    ap.add_argument("--start", type=int, default=1, help="с какого id начать (1)")
    ap.add_argument("--end", type=int, default=0,
                    help="на каком id закончить, включительно (0 = без ограничения, идти до конца)")
    ap.add_argument("--retry-rounds", type=int, default=5,
                    help="сколько раз повторно проверять id, которые не удалось проверить (5)")
    ap.add_argument("--workers", type=int, default=16, help="параллельных запросов (16)")
    ap.add_argument("--out", default="most-waiting", help="префикс файлов (без расширения)")
    ap.add_argument("--suffix", default="", help="суффикс в конце имени файла (перед .txt)")
    ap.add_argument("--min-count", type=int, default=1,
                    help="показывать игроков только с N и более подходящих рекордов (1 = все)")
    ap.add_argument("--check-videos", action="store_true",
                    help="проверять, доступно ли видео по ссылке (OK / УДАЛЕНО / ПРИВАТНОЕ)")
    ap.add_argument("--video-workers", type=int, default=8, help="параллельных проверок видео (8)")
    ap.add_argument("--top", type=int, default=0, help="оставить только N лучших игроков в каждом файле")
    args = ap.parse_args()

    global BASE_URL
    if args.base_url:
        BASE_URL = args.base_url

    if args.end and args.end < args.start:
        sys.exit("--end не может быть меньше --start")

    chunk = max(args.workers * 8, 64)
    results = []                                       # {"user_id", "records": [все waiting]}
    empty_streak = 0
    scanned = 0
    errors_in_row = 0
    failed = []                                        # id, которые не удалось проверить
    next_id = args.start
    finished = False
    t0 = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while not finished:
            last_id = next_id + chunk - 1
            if args.end:
                last_id = min(last_id, args.end)       # не выходим за --end
            ids = list(range(next_id, last_id + 1))
            next_id = last_id + 1
            futs = [(uid, pool.submit(scan_user, uid)) for uid in ids]
            for uid, fut in futs:                      # разбираем строго по порядку id
                try:
                    exists, recs, acc = fut.result()
                    errors_in_row = 0
                except Exception as e:
                    failed.append(uid)                 # запомним, проверим ещё раз в конце
                    print(f"  ! id {uid}: {e} (проверю позже)", file=sys.stderr)
                    if not isinstance(e, RateLimited): # 429 — не поломка, а просто «подожди»
                        errors_in_row += 1
                        if errors_in_row >= 20:
                            sys.exit("20 ошибок подряд — проверь --base-url / доступ к API")
                    continue                           # ошибка не считается «пустым» id
                scanned += 1
                if exists:
                    empty_streak = 0
                else:
                    empty_streak += 1
                if recs:
                    results.append({"user_id": uid, "records": recs, "accepted": acc})
                if uid >= args.min_scan and empty_streak >= args.stop_after:
                    print(f"Конец: {empty_streak} пустых id подряд, последний проверенный id {uid}",
                          file=sys.stderr)
                    finished = True
                    break
            if args.end and next_id > args.end:        # весь диапазон пройден
                finished = True
            print(f"  проверено {scanned} id (до {next_id - 1}), игроков с waiting: {len(results)}, "
                  f"{time.time() - t0:.0f}с", file=sys.stderr)

        # повторная проверка id, которые не удалось проверить (429 и т.п.)
        round_no = 0
        while failed and round_no < args.retry_rounds:
            round_no += 1
            pause = 30 * round_no                      # каждый раз ждём дольше
            print(f"Повтор {round_no}/{args.retry_rounds}: {len(failed)} id, пауза {pause}с",
                  file=sys.stderr)
            time.sleep(pause)
            still_failed = []
            futs = [(uid, pool.submit(scan_user, uid)) for uid in failed]
            for uid, fut in futs:
                try:
                    exists, recs, acc = fut.result()
                except Exception:
                    still_failed.append(uid)
                    continue
                if recs:
                    results.append({"user_id": uid, "records": recs, "accepted": acc})
            failed = still_failed
        if failed:
            print(f"Не удалось проверить {len(failed)} id: {failed}", file=sys.stderr)

        # делим по диапазонам, отсекаем по --min-count (до запроса ников)
        per_range = {}
        for lo, hi in RANGES:
            rows = []
            for r in results:
                recs = [x for x in r["records"] if in_range(x["placement"], lo, hi)]
                if recs and len(recs) >= args.min_count:
                    rows.append({"user_id": r["user_id"], "count": len(recs), "records": recs})
            per_range[(lo, hi)] = rows

        # отдельный список: ни одного accepted и все waiting — только в топ-150
        only_rows = []
        for r in results:
            if r["accepted"] == 0 and all(x["placement"] <= ONLY_TOP_LIMIT for x in r["records"]):
                if len(r["records"]) >= args.min_count:
                    only_rows.append({"user_id": r["user_id"], "count": len(r["records"]),
                                      "records": r["records"]})

        # ники — один раз для всех, кто попал хотя бы в один диапазон
        need = sorted({row["user_id"] for rows in list(per_range.values()) + [only_rows]
                       for row in rows})
        names = dict(zip(need, pool.map(fetch_username, need)))

    def prepare(rows):
        for row in rows:
            row["username"] = names[row["user_id"]]
        rows.sort(key=lambda r: (-r["count"], r["username"].lower()))
        return rows[:args.top] if args.top else rows

    outputs = []                                       # (label, title, rows)
    for (lo, hi), rows in per_range.items():
        label = range_label(lo, hi)
        outputs.append((label, f"Рекорды со статусом '{STATUS}', {label}", prepare(rows)))
    outputs.append((ONLY_TOP_LABEL,
                    f"Игроки без accepted-рекордов, у которых все '{STATUS}' — только в топ-{ONLY_TOP_LIMIT}",
                    prepare(only_rows)))

    # проверка видео: каждая уникальная ссылка проверяется один раз
    video_state = {}
    if args.check_videos:
        urls = sorted({rec["video_url"] for _, _, rows in outputs for r in rows
                       for rec in r["records"] if rec["video_url"]})
        print(f"Проверяю видео: {len(urls)} ссылок", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=args.video_workers) as vpool:
            video_state = dict(zip(urls, vpool.map(check_video, urls)))
        stats = {}
        for st in video_state.values():
            stats[st] = stats.get(st, 0) + 1
        print(f"Видео: {stats}", file=sys.stderr)

        # отдельный файл: все рекорды с удалённым/недоступным видео (без дублей между диапазонами)
        bad = {}
        for _, _, rows in outputs:
            for r in rows:
                for rec in r["records"]:
                    st = video_state.get(rec["video_url"])
                    if st and st not in ("ok", "unknown"):
                        b = bad.setdefault(r["user_id"], {"user_id": r["user_id"],
                                                          "username": r["username"], "recs": {}})
                        b["recs"][rec["record_id"]] = rec
        dead_rows = []
        for b in bad.values():
            recs = sorted(b["recs"].values(), key=lambda x: x["placement"])
            dead_rows.append({"user_id": b["user_id"], "username": b["username"],
                              "count": len(recs), "records": recs})
        dead_rows.sort(key=lambda r: (-r["count"], r["username"].lower()))
        outputs.append((DEAD_LABEL, f"Рекорды '{STATUS}' с удалённым или недоступным видео", dead_rows))

    # отдельный файл: рекорды со ссылкой на облако (Google Drive / Яндекс Диск / MEGA), без дублей
    cloud = {}
    for label, _, rows in outputs:
        if label == DEAD_LABEL:
            continue
        for r in rows:
            for rec in r["records"]:
                if is_cloud_link(rec["video_url"]):
                    c = cloud.setdefault(r["user_id"], {"user_id": r["user_id"],
                                                        "username": r["username"], "recs": {}})
                    c["recs"][rec["record_id"]] = rec
    cloud_rows = []
    for c in cloud.values():
        recs = sorted(c["recs"].values(), key=lambda x: x["placement"])
        cloud_rows.append({"user_id": c["user_id"], "username": c["username"],
                           "count": len(recs), "records": recs})
    cloud_rows.sort(key=lambda r: (-r["count"], r["username"].lower()))
    outputs.append((CLOUD_LABEL, f"Рекорды '{STATUS}' со ссылкой на Google Drive / Яндекс Диск / MEGA",
                    cloud_rows))

    for label, title, rows in outputs:
        lines = [title, ""]
        if failed:
            lines += [f"НЕ проверены (ошибки API): {failed}", ""]
        for i, r in enumerate(rows, 1):
            lines.append(f"{i}. {r['username']} (id {r['user_id']}) — {r['count']}")
            for rec in r["records"]:
                url = rec["video_url"] or ""
                st = video_state.get(url)
                tag = (VIDEO_TAGS.get(st) or f"[{st}]") if args.check_videos and url and st else ""
                lines.append(f"     #{rec['placement']} {rec['level']} — {rec['percent']}%  {tag} {url}".rstrip())
            lines.append("")
        path = f"{args.out}_{label}{args.suffix}.txt"
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        print(f"{label}: {len(rows)} игроков → {path}", file=sys.stderr)

    print("Готово", file=sys.stderr)


if __name__ == "__main__":
    main()
