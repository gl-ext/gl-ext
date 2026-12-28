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

Всегда пишутся ещё два файла:
    <out>_yt-accounts<suffix>.txt — игроки с 3 и более YouTube-каналами по links.json;
    <out>_same-video<suffix>.txt — разные рекорды (любой статус) с одним и тем же видео.

С --check-videos у каждой ссылки в итоговых файлах проверяется, доступно ли видео:
    [OK] доступно, [УДАЛЕНО] не найдено, [ПРИВАТНОЕ] закрыто/встраивание отключено,
    [?] проверить не удалось. Надёжно работает для YouTube (через oEmbed, без ключа);
    для остальных сайтов успех = [OK], а при ошибке пишется просто HTTP-код, например [404].

С --check-channels (нужен доступ к интернету, links.json берётся с GitHub): для каждого waiting-рекорда
с YouTube-ссылкой определяется канал (oEmbed) и сверяется с каналами игрока из links.json
(ключ = id игрока в глобале). Файл <out>_new-channels<suffix>.txt, два раздела (сверху — чужие):
    1) ЧУЖОЙ КАНАЛ — видео на канале, который в links.json числится за другим игроком;
    2) НОВЫЙ КАНАЛ — у игрока уже есть каналы, а это видео на новом (первый канал игрока не считается).

Файлы top* лежат в подпапке tops/ рядом с остальными результатами.

Только стандартная библиотека.
"""
import argparse
import http.client
import os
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
ACCOUNTS_LABEL = "yt-accounts"  # игроки с несколькими YouTube-каналами (по links.json)
MIN_CHANNELS = 3              # с какого числа каналов выводить
SAME_LABEL = "same-video"     # разные рекорды с одним и тем же видео
NEWCH_LABEL = "new-channels"  # новые/чужие YouTube-каналы (нужен --check-channels)
TOPS_DIR = "tops"            # подпапка для файлов top* внутри папки результатов
LINKS_URL = "https://raw.githubusercontent.com/ksojeweu/gd-rating/refs/heads/main/links.json"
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
    videos = []                                        # все рекорды с видео, любой статус
    offset = 0
    total = 0
    while True:
        try:
            resp = http_get(RECORDS_ENDPOINT, {"user_id": uid, "limit": PAGE_LIMIT, "offset": offset})
        except NoSuchUser:
            return False, [], 0, []
        data = resp.get("data") or {}
        records = data.get("records") or []
        total = data.get("total_count", total) or 0
        for rec in records:
            if rec.get("video_url"):
                lv = rec.get("level") or {}
                videos.append({"user_id": uid, "record_id": rec.get("id"), "level": lv.get("name"),
                               "placement": lv.get("placement"), "percent": rec.get("percent"),
                               "status": rec.get("status"), "video_url": rec["video_url"]})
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
    return total > 0, waiting, accepted, videos


YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
            "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com"}
VIDEO_TAGS = {"ok": "[OK]", "deleted": "[УДАЛЕНО]", "private": "[ПРИВАТНОЕ]", "unknown": "[?]"}


def _fetch(url, headers, read_body=False, retries=3):
    """(HTTP-код, тело или None). Код None — если ответа так и не получили."""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read(200_000).decode("utf-8", "replace") if read_body else None
                return r.status, body
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            return e.code, None
        except ValueError:                 # битая ссылка («unknown url type» и т.п.)
            return None, None
        except (OSError, http.client.HTTPException):   # URLError, таймаут, RemoteDisconnected, обрыв и т.п.
            time.sleep(2 * (attempt + 1))
    return None, None


def norm_channel(url):
    """Ссылка на YouTube-канал -> ключ для сравнения: '@handle' (в нижнем регистре),
    'channel/UC...', 'c/имя' или 'user/имя'. Не канал / не YouTube -> None."""
    if not url or not isinstance(url, str):
        return None
    u = url.strip()
    if "://" not in u:
        u = "https://" + u
    try:
        p = urllib.parse.urlparse(u)
    except ValueError:
        return None
    if (p.hostname or "").lower() not in YT_HOSTS:
        return None
    parts = urllib.parse.unquote(p.path).strip("/").split("/")
    if not parts or not parts[0]:
        return None
    if parts[0].startswith("@"):
        return parts[0].lower()
    if parts[0] == "channel" and len(parts) > 1:
        return "channel/" + parts[1]
    if parts[0] in ("c", "user") and len(parts) > 1:
        return parts[0] + "/" + parts[1].lower()
    return None


def check_video(url):
    """Обёртка: проверка видео никогда не должна ронять весь прогон. Возвращает (статус, канал)."""
    try:
        return _check_video(url)
    except Exception:
        return "unknown", None


def _check_video(url):
    """Возвращает (статус, канал):
    статус — 'ok' | 'deleted' | 'private' | 'unknown' | 'nolink' | HTTP-код строкой (не YouTube);
    канал — нормализованный ключ канала (только для доступных YouTube-видео), иначе None."""
    if not url:
        return "nolink", None
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return "unknown", None
    headers = {"User-Agent": "Mozilla/5.0 (most-waiting video check)", "Accept": "*/*"}
    if host in YT_HOSTS:
        api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
        code, body = _fetch(api, headers, read_body=True)
        if code == 200:
            channel = None
            try:
                channel = norm_channel(json.loads(body).get("author_url"))
            except (ValueError, AttributeError, TypeError):
                pass
            return "ok", channel
        if code == 404:
            return "deleted", None
        if code in (401, 403):
            return "private", None    # приватное, либо автор запретил встраивание
        return "unknown", None
    # не YouTube: успех (2xx/3xx) = OK, при ошибке возвращаем сам HTTP-код числом
    code, _ = _fetch(url, headers)
    if code is None:
        return "unknown", None
    if 200 <= code < 400:
        return "ok", None
    return str(code), None


def fetch_json(url, retries=5):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "most-waiting/3.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except (OSError, http.client.HTTPException, ValueError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{last} для {url}")


def load_links(url):
    """links.json -> (known, owners, names) или None, если не удалось загрузить.
    known: id игрока -> {ключи его YouTube-каналов}; owners: ключ канала -> {id игроков};
    names: id игрока -> _name."""
    try:
        data = fetch_json(url)
    except Exception as e:
        print(f"! links.json не загрузился ({e}) — проверку каналов пропускаю", file=sys.stderr)
        return None
    known, owners, names = {}, {}, {}
    for key, entry in data.items():
        try:
            uid = int(key)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        names[uid] = entry.get("_name") or f"id {uid}"
        ch = entry.get("channels")
        yt = ch.get("youtube") if isinstance(ch, dict) else []
        if isinstance(yt, str):
            yt = [yt]
        norms = {c for c in (norm_channel(x) for x in (yt or [])) if c}
        if norms:
            known[uid] = norms
            for c in norms:
                owners.setdefault(c, set()).add(uid)
    print(f"links.json: игроков {len(names)}, с YouTube-каналами {len(known)}", file=sys.stderr)
    return known, owners, names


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


def video_key(url):
    """Один и тот же ролик по разным ссылкам (youtu.be, watch?v=, ?si=...) -> один ключ."""
    url = url.strip()
    try:
        p = urllib.parse.urlparse(url if "://" in url else "https://" + url)
    except ValueError:
        return url
    host = (p.hostname or "").lower()
    parts = p.path.strip("/").split("/")
    query = urllib.parse.parse_qs(p.query)
    if host in YT_HOSTS:
        if host.endswith("youtu.be") and parts[0]:
            return "yt:" + parts[0]
        if "v" in query:
            return "yt:" + query["v"][0]
        if len(parts) > 1 and parts[0] in ("shorts", "live", "embed", "v"):
            return "yt:" + parts[1]
    if host == "drive.google.com":
        if "d" in parts[:-1]:
            return "drive:" + parts[parts.index("d") + 1]
        if "id" in query:
            return "drive:" + query["id"][0]
    return host + p.path.rstrip("/") + ("?" + p.query if p.query else "")


def place_order(rec):
    """Сначала самое сложное (#1); уровни без места в топе — в конце."""
    return (rec["placement"] is None, rec["placement"] or 0, rec["record_id"] or 0)


def same_video_groups(videos):
    groups = {}
    for rec in videos:
        groups.setdefault(video_key(rec["video_url"]), {})[rec["record_id"]] = rec
    result = [sorted(g.values(), key=place_order) for g in groups.values() if len(g) > 1]
    result.sort(key=lambda g: place_order(g[0]))
    return result


def fetch_username(uid):
    try:
        resp = http_get(USER_ENDPOINT, {"id": uid})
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
    ap.add_argument("--check-channels", action="store_true",
                    help="искать waiting-рекорды, добавляющие игроку новый или чужой YouTube-канал")
    ap.add_argument("--links-url", default=LINKS_URL, help="адрес links.json")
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
    all_videos = []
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
                    exists, recs, acc, vids = fut.result()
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
                all_videos += vids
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
                    exists, recs, acc, vids = fut.result()
                except Exception:
                    still_failed.append(uid)
                    continue
                all_videos += vids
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
        same = same_video_groups(all_videos)
        all_links = load_links(args.links_url)
        many = {uid: ch for uid, ch in all_links[0].items() if len(ch) >= MIN_CHANNELS} if all_links else {}
        need = sorted(set(need) | set(many) | {rec["user_id"] for g in same for rec in g})
        names = dict(zip(need, pool.map(fetch_username, need)))
        if all_links:                                  # если API не отдал ник — берём из links.json
            for uid in need:
                if names[uid] == f"id {uid}":
                    names[uid] = all_links[2].get(uid, names[uid])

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
    video_info = {}                                    # url -> (статус, канал)
    video_state = {}                                   # url -> статус
    links = all_links if args.check_channels else None
    if args.check_videos or links:
        urls = {rec["video_url"] for _, _, rows in outputs for r in rows
                for rec in r["records"] if rec["video_url"]}
        if links:                                      # каналы смотрим у ВСЕХ waiting-рекордов, не только у выведенных
            urls |= {rec["video_url"] for r in results for rec in r["records"] if rec["video_url"]}
        urls = sorted(urls)
        print(f"Проверяю видео: {len(urls)} ссылок", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=args.video_workers) as vpool:
            video_info = dict(zip(urls, vpool.map(check_video, urls)))
        video_state = {u: v[0] for u, v in video_info.items()}
        stats = {}
        for st in video_state.values():
            stats[st] = stats.get(st, 0) + 1
        print(f"Видео: {stats}", file=sys.stderr)

    if args.check_videos:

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

    top_labels = {range_label(lo, hi) for lo, hi in RANGES}
    out_dir, out_base = os.path.split(args.out)

    def out_path(label):
        folder = os.path.join(out_dir, TOPS_DIR) if label in top_labels else out_dir
        os.makedirs(folder or ".", exist_ok=True)
        return os.path.join(folder, f"{out_base}_{label}{args.suffix}.txt")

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
        path = out_path(label)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        print(f"{label}: {len(rows)} игроков → {path}", file=sys.stderr)

    def save(label, lines):
        path = out_path(label)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        print(f"{label} → {path}", file=sys.stderr)

    # игроки с большим числом YouTube-каналов
    if all_links:
        lines = [f"Игроки с {MIN_CHANNELS}+ YouTube-каналами (по links.json)", ""]
        order = sorted(many, key=lambda u: (-len(many[u]), names[u].lower()))
        for i, uid in enumerate(order, 1):
            lines.append(f"{i}. {names[uid]} (id {uid}) — {len(many[uid])}")
            lines += [f"     https://www.youtube.com/{c}" for c in sorted(many[uid])]
            lines.append("")
        save(ACCOUNTS_LABEL, lines)

    # разные рекорды с одним и тем же видео
    lines = ["Разные рекорды с одним и тем же видео (сначала самые сложные уровни)", ""]
    if failed:
        lines += [f"НЕ проверены (ошибки API): {failed}", ""]
    for i, group in enumerate(same, 1):
        lines.append(f"{i}. {group[0]['video_url']} — рекордов: {len(group)}")
        for rec in group:
            place = f"#{rec['placement']}" if rec["placement"] is not None else "без места"
            lines.append(f"     {place} {rec['level']} — {rec['percent']}%  {names[rec['user_id']]} "
                         f"(id {rec['user_id']}) [{rec['status']}]  {rec['video_url']}")
        lines.append("")
    save(SAME_LABEL, lines)

    # новые / чужие YouTube-каналы (по links.json)
    if links:
        known, owners, link_names = links
        foreign, fresh = {}, {}            # uid -> {канал: {...}}
        for r in results:
            uid = r["user_id"]
            mine = known.get(uid, set())
            for rec in r["records"]:
                info = video_info.get(rec["video_url"])
                ch = info[1] if info else None
                if not ch or ch in mine:
                    continue
                others = owners.get(ch, set()) - {uid}
                if others:                 # канал числится за другим игроком
                    slot = foreign.setdefault(uid, {}).setdefault(ch, {"owners": others, "recs": {}})
                elif mine:                 # у игрока уже есть каналы, это — новый
                    slot = fresh.setdefault(uid, {}).setdefault(ch, {"recs": {}})
                else:                      # первый канал игрока — не считается
                    continue
                slot["recs"][rec["record_id"]] = rec

        missing = sorted((set(foreign) | set(fresh)) - set(names))
        if missing:
            with ThreadPoolExecutor(max_workers=args.video_workers) as npool:
                names.update(zip(missing, npool.map(fetch_username, missing)))

        def yt_url(ch):
            return "https://www.youtube.com/" + ch

        def section(title, data, kind):
            rows = sorted(((uid, chans, sum(len(c["recs"]) for c in chans.values()))
                           for uid, chans in data.items()),
                          key=lambda x: (-x[2], names[x[0]].lower()))
            lines = ["═" * 8 + f" {title} " + "═" * 8, f"(игроков: {len(rows)})", ""]
            if not rows:
                lines += ["— нет —", ""]
            for i, (uid, chans, total) in enumerate(rows, 1):
                head = f"{i}. {names[uid]} (id {uid}) — {total}"
                if kind == "fresh":
                    head += "; уже известные каналы: " + ", ".join(yt_url(c) for c in sorted(known[uid]))
                lines.append(head)
                for ch, c in sorted(chans.items()):
                    if kind == "foreign":
                        who = ", ".join(f"{link_names.get(o, 'id ' + str(o))} (id {o})"
                                        for o in sorted(c["owners"]))
                        lines.append(f"   чужой канал {yt_url(ch)} — принадлежит: {who}")
                    else:
                        lines.append(f"   новый канал {yt_url(ch)}")
                    for rec in sorted(c["recs"].values(), key=lambda x: x["placement"]):
                        lines.append(f"     #{rec['placement']} {rec['level']} — {rec['percent']}%  {rec['video_url']}")
                lines.append("")
            return lines

        lines = [f"Рекорды '{STATUS}', добавляющие игроку YouTube-канал (сверка с links.json)", ""]
        if failed:
            lines += [f"НЕ проверены (ошибки API): {failed}", ""]
        lines += section("ЧУЖОЙ КАНАЛ — видео на канале другого игрока", foreign, "foreign")
        lines += section("НОВЫЙ КАНАЛ — у игрока уже есть другие каналы, а это видео на новом", fresh, "fresh")
        path = out_path(NEWCH_LABEL)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        print(f"{NEWCH_LABEL}: чужих {len(foreign)}, новых {len(fresh)} игроков → {path}", file=sys.stderr)

    print("Готово", file=sys.stderr)


if __name__ == "__main__":
    main()
