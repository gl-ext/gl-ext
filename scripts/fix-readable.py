#!/usr/bin/env python3
"""
fix-readable.py — переводит fix.json (merges / removals) в читаемые txt.

Читает fix.json из репозитория gd-rating (тот же, где links.json) и пишет два файла:
    <out>-twinks.txt    — merges: кого оставляем и какие аккаунты (твинки) в него вливаются;
    <out>-removals.txt  — removals: чужие видео. По каждому видео показано, у кого его надо
                          убрать, кто настоящий владелец и под какими уровнями это видео
                          стоит у каждого из них (берётся из API demonlist, user/record/list).

Структура fix.json:
    "merges":   [{"keep": 72, "keep_name": "delsix", "absorb": [{"id": 6996, "name": "dels1x"}]}, ...]
    "removals": [{"user": 878, "name": "Blankb", "videos": ["rdNBuBUSTLg"], "shared_with": 5890}, ...]
    user        — аккаунт, у которого видео нужно убрать;
    shared_with — аккаунт, у которого то же видео (настоящий владелец).
    Если в вашем fix.json наоборот — поменяйте USER_IS_OWNER на True.

Уже исправленное в основные файлы НЕ попадает, а пишется в отдельный файл (--done-out,
в workflow он уходит артефактом и не коммитится). Исправленным считается:
    - аккаунт забанен, пустой (нет рекордов) или не найден;
    - у аккаунта, с которого надо убрать видео, уже нет рекорда с этим видео.
Если проверить не удалось (ошибка API) — запись остаётся в основных файлах.

Примеры:
    python fix-readable.py
    python fix-readable.py --no-levels        # без запросов к API (только список из fix.json)
    python fix-readable.py --fix-url ./fix.json

Только стандартная библиотека.
"""
import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# ───────────── НАСТРОЙКИ ─────────────
FIX_URL = "https://raw.githubusercontent.com/ksojeweu/gd-rating/refs/heads/main/fix.json"
BASE_URL = "https://api.demonlist.org"
RECORDS_ENDPOINT = "user/record/list"
USER_ENDPOINT = "user/get"
PAGE_LIMIT = 50
API_TOKEN = ""
USER_IS_OWNER = False    # False: "user" — у кого убрать, "shared_with" — владелец; True — наоборот
# ─────────────────────────────────────


class NoSuchUser(Exception):
    pass


def http_get(path, params=None, retries=5):
    url = f"{BASE_URL.rstrip('/')}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": "fix-readable/1.0", "Accept": "application/json"}
    if API_TOKEN:
        headers["Authorization"] = API_TOKEN
    last = None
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
                ra = e.headers.get("Retry-After", "")
                time.sleep(min(int(ra) if ra.isdigit() else 5 * (attempt + 1), 60))
            else:
                time.sleep(1.5 * (attempt + 1))
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as e:
            last = str(e)
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{last} для {url}")


def load_fix(src):
    """fix.json по ссылке или из локального файла."""
    if "://" not in src:
        with open(src, encoding="utf-8") as f:
            return json.load(f)
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(src, headers={"User-Agent": "fix-readable/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except (OSError, http.client.HTTPException, ValueError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    sys.exit(f"Не удалось загрузить fix.json: {last}")


def get_user(uid):
    """('ok', data) | ('missing', None) | ('error', None).
    По документации user/get принимает параметр id; на всякий случай пробуем и user_id."""
    missing = 0
    for param in ("id", "user_id"):
        try:
            resp = http_get(USER_ENDPOINT, {param: uid})
        except NoSuchUser:
            missing += 1
            continue
        except Exception:
            continue
        d = resp.get("data") or {}
        if isinstance(d.get("user"), dict):
            d = d["user"]
        if d:
            return "ok", d
    return ("missing", None) if missing == 2 else ("error", None)


def fetch_username(uid):
    status, d = get_user(uid)
    return (d.get("username") or d.get("name")) if status == "ok" else None


def record_total(uid):
    """Сколько всего рекордов у игрока (None — не удалось узнать)."""
    try:
        resp = http_get(RECORDS_ENDPOINT, {"user_id": uid, "limit": 1, "offset": 0})
    except NoSuchUser:
        return 0
    except Exception:
        return None
    return (resp.get("data") or {}).get("total_count") or 0


def account_state(uid):
    """Причина, по которой аккаунт уже «исправлен» (не найден / забанен / пустой), иначе None."""
    status, d = get_user(uid)
    if status == "missing":
        return "аккаунт не найден"
    if status == "ok" and d.get("is_banned"):
        return "аккаунт забанен"
    if record_total(uid) == 0:
        return "аккаунт пустой (нет рекордов)"
    return None


def user_records(uid):
    """Все рекорды игрока (любой статус) — для поиска нужного видео."""
    recs, offset = [], 0
    while True:
        try:
            resp = http_get(RECORDS_ENDPOINT, {"user_id": uid, "limit": PAGE_LIMIT, "offset": offset})
        except NoSuchUser:
            return recs
        data = resp.get("data") or {}
        records = data.get("records") or []
        total = data.get("total_count") or 0
        for rec in records:
            lvl = rec.get("level") or {}
            recs.append({"id": rec.get("id"), "level": lvl.get("name"), "placement": lvl.get("placement"),
                         "percent": rec.get("percent"), "status": rec.get("status"),
                         "video_url": rec.get("video_url")})
        offset += PAGE_LIMIT
        if not records or offset >= total:
            break
    return recs


def safe_records(uid):
    try:
        return user_records(uid)
    except Exception as e:
        print(f"  ! рекорды id {uid}: {e}", file=sys.stderr)
        return None                                    # None = не удалось получить


def ids_of(x):
    """shared_with может быть числом, списком чисел или списком {id, name}."""
    if x is None:
        return []
    if isinstance(x, (int, str)):
        return [x]
    out = []
    for it in x:
        out += [it.get("id")] if isinstance(it, dict) else [it]
    return [i for i in out if i is not None]


def label(name, uid):
    return f"{name} (id {uid})" if name else f"id {uid}"


def video_link(vid):
    return vid if "://" in vid else f"https://youtu.be/{vid}"


def rec_line(r):
    pl = f"#{r['placement']}" if r["placement"] is not None else "#?"
    return f"{pl} {r['level']} — {r['percent']}%  [{r['status']}]"


def main():
    ap = argparse.ArgumentParser(description="fix.json -> читаемые txt")
    ap.add_argument("--fix-url", default=FIX_URL, help="ссылка на fix.json или путь к файлу")
    ap.add_argument("--base-url", help="база API, если отличается от https://api.demonlist.org")
    ap.add_argument("--workers", type=int, default=16, help="параллельных запросов (16)")
    ap.add_argument("--out", default="fix", help="префикс файлов (без расширения)")
    ap.add_argument("--done-out", default="fix-done.txt",
                    help="куда писать уже исправленное (в workflow — артефакт, не коммит)")
    ap.add_argument("--no-levels", action="store_true", help="не ходить в API: без уровней, ников и проверки «уже исправлено»")
    args = ap.parse_args()

    global BASE_URL
    if args.base_url:
        BASE_URL = args.base_url

    fix = load_fix(args.fix_url)
    merges = fix.get("merges") or []
    removals = fix.get("removals") or []
    extra = [k for k in fix if k not in ("merges", "removals")]
    if extra:
        print(f"В fix.json есть ещё разделы, их не трогаю: {extra}", file=sys.stderr)

    check = not args.no_levels
    pool = ThreadPoolExecutor(max_workers=args.workers)

    # ───── твинки ─────
    absorb_reason = {}                                 # id вливаемого аккаунта -> причина «уже исправлено»
    if check:
        ids = sorted({a.get("id") if isinstance(a, dict) else a
                      for m in merges for a in (m.get("absorb") or [])} - {None})
        print(f"Проверяю вливаемые аккаунты: {len(ids)}", file=sys.stderr)
        absorb_reason = dict(zip(ids, pool.map(account_state, ids)))

    tw_lines, tw_done = [], []
    pending_merges = 0
    for m in merges:
        todo, done = [], []
        for a in m.get("absorb") or []:
            aid = a.get("id") if isinstance(a, dict) else a
            nm = a.get("name") if isinstance(a, dict) else None
            (done if absorb_reason.get(aid) else todo).append((aid, nm))
        if todo:
            pending_merges += 1
            tw_lines.append(f"{pending_merges}. {label(m.get('keep_name'), m.get('keep'))}")
            for aid, nm in todo:
                tw_lines.append(f"     ← {label(nm, aid)}")
            tw_lines.append("")
        for aid, nm in done:
            tw_done.append(f"{label(m.get('keep_name'), m.get('keep'))} ← {label(nm, aid)} — {absorb_reason[aid]}")

    # ───── чужие видео ─────
    # (убрать у, владелец) для каждой записи; owner/remove зависят от USER_IS_OWNER
    entries = []
    for e in removals:
        user, shared = e.get("user"), ids_of(e.get("shared_with"))
        if not shared:
            shared = [None]
        for other in shared:
            remove_id, owner_id = (other, user) if USER_IS_OWNER else (user, other)
            entries.append({"remove": remove_id, "owner": owner_id,
                            "videos": [str(v) for v in (e.get("videos") or [])]})

    names = {}
    for e in removals:
        if e.get("user") is not None and e.get("name"):
            names[e["user"]] = e["name"]
    remove_reason = {}                                 # id аккаунта «убрать у» -> причина
    records = {}
    if check:
        rm_ids = sorted({en["remove"] for en in entries if en["remove"] is not None})
        print(f"Проверяю аккаунты «убрать у»: {len(rm_ids)}", file=sys.stderr)
        remove_reason = dict(zip(rm_ids, pool.map(account_state, rm_ids)))
        # рекорды нужны только для тех записей, которые ещё не исправлены целиком
        live = [en for en in entries if not remove_reason.get(en["remove"])]
        need = sorted({i for en in live for i in (en["remove"], en["owner"]) if i is not None})
        print(f"Запрашиваю рекорды: {len(need)} игроков", file=sys.stderr)
        records = dict(zip(need, pool.map(safe_records, need)))
        everyone = sorted({i for en in entries for i in (en["remove"], en["owner"]) if i is not None})
        missing = [i for i in everyone if i not in names]
        for uid, nm in zip(missing, pool.map(fetch_username, missing)):
            if nm:
                names[uid] = nm
    pool.shutdown()

    def classify(en, vid):
        """Причина «уже исправлено» для видео или None, если ещё надо править."""
        rm = en["remove"]
        if not check or rm is None:
            return None
        if remove_reason.get(rm):
            return remove_reason[rm]
        recs = records.get(rm)
        if recs is None:                               # не удалось получить — оставляем в основном файле
            return None
        if not any(vid in (r["video_url"] or "") for r in recs):
            return "у аккаунта уже нет рекорда с этим видео"
        return None

    rl, rd = [], []                                    # основной список / «уже исправлено»
    n_todo = n_done = vids_todo = vids_done = 0
    for en in entries:
        rm, ow = en["remove"], en["owner"]
        rm_name, ow_name = names.get(rm), names.get(ow)
        head = [f"УБРАТЬ У: {label(rm_name, rm)}",
                f"ВЛАДЕЛЕЦ: {label(ow_name, ow) if ow is not None else '—'}"]
        todo, done = [], []
        for vid in en["videos"]:
            reason = classify(en, vid)
            (done if reason else todo).append((vid, reason))

        if todo:
            n_todo += 1
            vids_todo += len(todo)
            rl.append(f"{n_todo}. {head[0]}")
            rl.append(f"   {head[1]}")
            for vid, _ in todo:
                rl.append(f"   видео {vid}  {video_link(vid)}")
                if not check:
                    continue
                for uid, title in ((ow, "у владельца"), (rm, f"у {rm_name or rm} (лишнее)")):
                    if uid is None:
                        continue
                    recs = records.get(uid)
                    if recs is None:
                        rl.append(f"       {title}: не удалось получить рекорды")
                        continue
                    got = [r for r in recs if vid in (r["video_url"] or "")]
                    if not got:
                        rl.append(f"       {title}: рекордов с этим видео нет")
                        continue
                    rl.append(f"       {title}:")
                    for r in sorted(got, key=lambda r: (r["placement"] is None, r["placement"] or 0)):
                        rl.append(f"         {rec_line(r)}")
            rl.append("")
        if done:
            n_done += 1
            vids_done += len(done)
            rd.append(f"{n_done}. {head[0]}")
            rd.append(f"   {head[1]}")
            for vid, reason in done:
                rd.append(f"   видео {vid}  {video_link(vid)} — {reason}")
            rd.append("")

    tw_head = [f"Твинки (merges из fix.json): осталось {pending_merges}"
               + (f", уже исправлено {len(tw_done)} (в артефакте fix-done)" if tw_done else ""),
               "Слева — аккаунт, который остаётся, ниже — аккаунты, которые в него вливаются.", ""]
    rm_head = [f"Чужие видео (removals из fix.json): осталось записей {n_todo}, видео {vids_todo}"
               + (f"; уже исправлено видео {vids_done} (в артефакте fix-done)" if vids_done else ""),
               "УБРАТЬ У — аккаунт, у которого видео не должно быть; ВЛАДЕЛЕЦ — чьё видео на самом деле.", ""]

    def write(path, content):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(content))
        print(f"→ {path}", file=sys.stderr)

    write(f"{args.out}-twinks.txt", tw_head + tw_lines)
    write(f"{args.out}-removals.txt", rm_head + rl)
    if check:
        done_lines = [f"Уже исправлено (не попало в основные файлы): твинков {len(tw_done)}, "
                      f"чужих видео {vids_done}", "",
                      "══════ ТВИНКИ ══════", ""]
        done_lines += [f"{i}. {t}" for i, t in enumerate(tw_done, 1)] or ["— нет —"]
        done_lines += ["", "══════ ЧУЖИЕ ВИДЕО ══════", ""]
        done_lines += rd or ["— нет —"]
        write(args.done_out, done_lines)

    print("Готово", file=sys.stderr)


if __name__ == "__main__":
    main()
