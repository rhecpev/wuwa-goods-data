"""명조 굿즈 도감 로컬 서버

index.html을 띄우고, JSON 생성 탭의 "프로젝트 폴더에 저장"과 캐릭터 탭의 추가·수정·삭제, 추가 탭의 시리즈·굿즈 저장,
굿즈 탭의 굿즈 수정·삭제, 올리기 탭의 커밋·푸시를 받아 준다.

goods.json을 저장할 때 굿즈마다 바뀌지 않는 번호(goodsUid)를 붙인다. 번호는 goods_ids.json에 사진 경로별로 적어 두고,
굿즈 탭에서 이름을 바꾸면 번호도 새 경로로 옮긴다. 탐색기에서 직접 이름을 바꾼 굿즈는 새 굿즈로 보고 새 번호를 받는다. 올리기 탭은 푸시 전에 빠진 번호를 채운다.

사용법:
    python serve.py            # http://127.0.0.1:8765
    python serve.py 9000       # 포트 지정
    pythonw serve.py --no-open # 창 없이 실행 (Windows 시작 시 자동 실행용)
"""

import datetime
import base64
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# 굿즈 데이터 번역표(i18n/source.txt → en/ja/zh.json). 번역 탭과 올리기가 쓴다.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "i18n"))
import build as i18n_build  # noqa: E402

i18n_lock = threading.Lock()

# 목록용 썸네일(thumb/). 올리기 탭이 푸시 전에 사진에 맞춘다.
import thumbs  # noqa: E402

thumbs_lock = threading.Lock()


def find_git():
    """Git for Windows 를 쓴다. PATH 에 먼저 잡히는 msys2 git(devkitPro 등)은
    255바이트가 넘는 파일 이름을 못 읽어 커밋이 실패한다."""
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramW6432", ""), os.environ.get("LOCALAPPDATA", "") + r"\Programs"):
        path = os.path.join(base, "Git", "cmd", "git.exe") if base else ""
        if path and os.path.isfile(path):
            return path
    return "git"


GIT = find_git()

# 캐릭터 공식 이름: encore.moe API(명조 대미지 계산기와 같은 곳)에서 언어별 목록을 받아 Id 로 맞춘다. 하루 동안 기억한다.
ENCORE_LIST = "https://api-v2.encore.moe/api/{lang}/character"
ENCORE_LANGS = (("ko", "ko"), ("en", "en"), ("ja", "ja"), ("zh", "zh-Hans"))
# 굿즈 데이터의 이름과 API 이름이 다른 캐릭터
ENCORE_ALIAS = {"양양현령": "양양 · 현령", "루크": "루크 · 헤르센"}
_encore_cache = {"time": 0, "names": None}


def encore_names():
    """{한국어 이름: [영어, 일본어, 중국어]}. 못 받으면 빈 사전."""
    if _encore_cache["names"] is not None and time.time() - _encore_cache["time"] < 86400:
        return _encore_cache["names"]
    import urllib.request
    lists = {}
    try:
        for key, code in ENCORE_LANGS:
            req = urllib.request.Request(ENCORE_LIST.format(lang=code), headers={"User-Agent": "wuwa-goods-data"})
            with urllib.request.urlopen(req, timeout=20) as r:
                lists[key] = {row["Id"]: row["Name"] for row in json.loads(r.read().decode("utf-8")).get("roleList", [])}
    except Exception as e:
        print(f"encore 캐릭터 목록 받기 실패: {e}")
        return _encore_cache["names"] or {}
    names = {}
    for rid, ko in lists["ko"].items():
        names.setdefault(ko.strip(), [lists[k].get(rid, "") for k in ("en", "ja", "zh")])
    for mine, theirs in ENCORE_ALIAS.items():
        if theirs in names:
            names[mine] = names[theirs]
    _encore_cache.update(time=time.time(), names=names)
    return names

# 저장을 허용하는 파일 (이 외의 이름은 거부)
SAVE_FILES = ("series.json", "goods.json", "categories.json", "upcoming.json")

RAW_PREFIX = "https://raw.githubusercontent.com/rhecpev/wuwa-goods-data/refs/heads/main/"
BAD_NAME_CHARS = '_,/\\:*?"<>|.'
GOODS_KEY = ("goodsSeries", "goodsReleaseDate", "goodsChara", "goodsCategory", "goodsPrice", "goodsMemo")
MAX_BODY = 60 * 1024 * 1024
MAX_UPLOAD = 1024 * 1024 * 1024

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif")
BAD_PATH_CHARS = '/\\:*?"<>|'

# 굿즈 번호 대장. {"next": 다음에 줄 번호, "ids": {"시리즈폴더/goods/파일명": 번호}}
# 지운 굿즈의 번호는 다시 쓰지 않는다. 앱의 옛 버전이 goodsId를 읽을 수 있어서 번호는 goodsUid 칸에 따로 둔다.
IDS_FILE = "goods_ids.json"
PICTURE_PREFIX = RAW_PREFIX + "picture/"
ids_lock = threading.Lock()

# 굿즈 추가가 실패하면 원인을 나중에 볼 수 있게 여기에 적는다 (커밋되지 않음)
ERROR_LOG = "upload_errors.log"
log_lock = threading.Lock()


def json_text(data):
    """index.html의 JSON.stringify(data, null, 2)와 바이트 단위로 같은 CRLF 텍스트"""
    return json.dumps(data, ensure_ascii=False, indent=2).replace("\n", "\r\n")


def write_text(path, text):
    """다 쓴 뒤에 바꿔 끼운다. 쓰다가 멈춰도 원래 파일이 반쯤 잘린 채로 남지 않는다.
    newline=""로 줄바꿈(CRLF)을 받은 그대로 쓴다."""
    with open(path + ".tmp", "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def load_ids(directory):
    path = os.path.join(directory, IDS_FILE)
    if not os.path.isfile(path):
        return {"next": 1, "ids": {}}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_ids(directory, registry):
    write_text(os.path.join(directory, IDS_FILE), json_text(registry))


def with_uids(goods, registry):
    """굿즈마다 goodsUid를 goodsId 바로 뒤에 붙인다. 대장에 없는 굿즈는 새 번호를 받는다."""
    ids = registry["ids"]
    # 대장을 잃었거나 덜 적혔어도, goods.json에 이미 적힌 번호는 그대로 쓰고 새 번호와 겹치지 않게 한다
    used = set(ids.values())
    for item in goods:
        existing = item.get("goodsUid")
        if isinstance(existing, int) and existing > 0:
            registry["next"] = max(registry["next"], existing + 1)
    registry["next"] = max([registry["next"]] + [uid + 1 for uid in used])
    result = []
    for item in goods:
        url = str(item.get("goodsUrl", ""))
        path = url[len(PICTURE_PREFIX):] if url.startswith(PICTURE_PREFIX) else url
        uid = ids.get(path)
        existing = item.get("goodsUid")
        if not uid and isinstance(existing, int) and existing > 0 and existing not in used:
            uid = existing
            ids[path] = uid
            used.add(uid)
        if not uid:
            uid = registry["next"]
            registry["next"] += 1
            ids[path] = uid
        ordered = {} if "goodsId" in item else {"goodsUid": uid}
        for key, value in item.items():
            if key == "goodsUid":
                continue
            ordered[key] = value
            if key == "goodsId":
                ordered["goodsUid"] = uid
        result.append(ordered)
    return result


def with_added_dates(series, saved):
    """시리즈마다 추가일(seriesAdded, 앱의 '추가순' 정렬에 쓴다)을 채운다.
    이미 적힌 날짜 → 저장돼 있던 같은 이름의 날짜 → 오늘 순으로 쓴다."""
    dates = {item.get("seriesNm"): item["seriesAdded"] for item in saved if item.get("seriesAdded")}
    today = datetime.date.today().isoformat()
    return [{**item, "seriesAdded": item.get("seriesAdded") or dates.get(item.get("seriesNm")) or today} for item in series]


def bad_path_part(value):
    """폴더명·파일명으로 쓸 수 없는 값인지"""
    if not value or value != value.strip() or value.endswith("."):
        return True
    return any(ch in BAD_PATH_CHARS or ord(ch) < 32 for ch in value)


def goods_content(item, valid_characters):
    """굿즈 정보로 확장자를 뺀 파일명(캐릭터_카테고리_가격_메모)을 만든다. (파일명, 오류)"""
    charas = [c.strip() for c in str(item.get("chara", "")).split(",") if c.strip()]
    category = str(item.get("category", "")).strip()
    price = str(item.get("price", "")).strip()
    memo = str(item.get("memo", "")).strip()
    ext = str(item.get("ext", "")).lower()

    missing = [c for c in charas if c not in valid_characters]
    if not charas or missing:
        return None, f"등록되지 않은 캐릭터: {', '.join(missing) or '(없음)'}"
    if not category or not price or "_" in category or "_" in price:
        return None, f"카테고리·가격이 비었거나 _ 가 들어 있습니다: {category} / {price}"
    if ext not in IMAGE_EXTS:
        return None, f"이미지 형식을 쓸 수 없습니다: {ext}"

    content = "_".join([",".join(charas), category, price] + ([memo] if memo else []))
    if bad_path_part(content + ext):
        return None, f"파일명에 쓸 수 없는 글자가 있습니다: {content + ext}"
    return content, None


class Handler(SimpleHTTPRequestHandler):

    def end_headers(self):
        # JSON, 폴더 목록, 캐릭터 이미지는 항상 최신으로 읽게 한다 (굿즈 이미지는 캐시 허용)
        path = self.path.split("?")[0]
        if path.endswith(".json") or path.endswith("/") or path.startswith(("/api/", "/character/")):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def reply(self, status, data):
        if status >= 400 and self.path == "/api/goods":
            self.log_upload_error(data.get("error", ""))
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_upload_error(self, error):
        # 굿즈 추가 실패: 언제, 왜, 어떤 파일들을 받았는지 적는다
        info = getattr(self, "upload_info", None) or {}
        lines = [f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {error}"]
        for key in ("content_length", "received", "meta_length", "image_bytes", "declared_bytes", "folder"):
            if key in info:
                lines.append(f"  {key}: {info[key]}")
        for item in info.get("files", []):
            lines.append(f"  - {item}")
        try:
            with log_lock, open(os.path.join(self.directory, ERROR_LOG), "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n\n")
        except OSError as e:
            print("오류 기록 실패:", e)
        print("굿즈 추가 실패:", error)

    # 이 PC에서 연 관리자 페이지만 받아 준다. 주소를 이 PC로 바꿔치기하는 공격(DNS 리바인딩)이나
    # 다른 웹사이트가 보낸 요청은 Host·Origin 이 localhost 가 아니므로 거절한다.
    LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")

    def is_local_request(self):
        def host_of(value):
            value = (value or "").strip()
            if "://" in value:
                value = value.split("://", 1)[1]
            value = value.split("/", 1)[0]
            if value.startswith("["):
                return value.split("]", 1)[0] + "]"
            return value.rsplit(":", 1)[0] if ":" in value else value
        if host_of(self.headers.get("Host")) not in self.LOCAL_HOSTS:
            return False
        origin = self.headers.get("Origin")
        return not origin or host_of(origin) in self.LOCAL_HOSTS

    def do_GET(self):
        if not self.is_local_request():
            self.reply(403, {"error": "허용되지 않은 요청"})
            return
        if self.path == "/api/ping":
            self.reply(200, {"save": True, "files": list(SAVE_FILES)})
            return
        if self.path == "/api/git/status":
            self.git_status()
            return
        if self.path == "/api/i18n":
            self.i18n_status()
            return
        if self.path.startswith("/api/i18n/goods"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query).get("q", [""])[0]
            self.i18n_goods_search(q)
            return
        if self.path == "/api/i18n/encore":
            self.reply(200, {"names": encore_names()})
            return
        super().do_GET()

    def do_POST(self):
        if not self.is_local_request():
            self.reply(403, {"error": "허용되지 않은 요청"})
            return
        if self.path not in ("/api/save", "/api/character", "/api/goods", "/api/goods/edit", "/api/series/edit", "/api/git/push", "/api/i18n", "/api/i18n/goods", "/api/upcoming/image"):
            self.reply(404, {"error": "없는 주소"})
            return

        # 다른 사이트가 몰래 호출하지 못하게, 교차 출처로는 붙일 수 없는 헤더를 요구한다
        if self.headers.get("X-Goods-Save") != "1":
            self.reply(403, {"error": "허용되지 않은 요청"})
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > (MAX_UPLOAD if self.path == "/api/goods" else MAX_BODY):
                raise ValueError("요청이 너무 큽니다")
            raw = self.rfile.read(length)
            if self.path == "/api/goods":
                self.upload_info = {"content_length": length, "received": len(raw)}
            # 굿즈 추가는 [정보 길이 4바이트][정보 JSON][이미지들] 순서의 바이너리로 온다
            body = None if self.path == "/api/goods" else json.loads(raw.decode("utf-8"))
        except Exception as e:
            self.reply(400, {"error": f"요청 오류: {e}"})
            return

        if self.path == "/api/save":
            self.save_json(body)
        elif self.path == "/api/character":
            self.character(body)
        elif self.path == "/api/goods":
            self.add_goods(raw)
        elif self.path == "/api/goods/edit":
            self.edit_goods(body)
        elif self.path == "/api/series/edit":
            self.edit_series(body)
        elif self.path == "/api/i18n":
            self.i18n_save(body)
        elif self.path == "/api/i18n/goods":
            self.i18n_goods_save(body)
        elif self.path == "/api/upcoming/image":
            self.upcoming_image(body)
        else:
            self.git_push(body)

    def save_json(self, body):
        files = body.get("files") or {}

        # 하나라도 이상하면 아무것도 쓰지 않는다
        goods = None
        for name, text in files.items():
            if name not in SAVE_FILES:
                self.reply(400, {"error": f"저장할 수 없는 파일: {name}"})
                return
            try:
                data = json.loads(text)
            except Exception as e:
                self.reply(400, {"error": f"{name} 내용 오류: {e}"})
                return
            if name == "goods.json":
                goods = data
                # 빈 목록이 올라가면 앱이 모든 사용자의 굿즈(보유 기록 포함)를 지우려 한다
                if not isinstance(data, list) or not data:
                    self.reply(400, {"error": "goods.json이 비어 있어 저장하지 않았습니다. picture 폴더를 읽었는지 확인하세요."})
                    return

            # 한 시리즈 안에 캐릭터·카테고리·가격·메모가 전부 같은 굿즈가 있으면 안 된다
            if name == "goods.json":
                seen = set()
                for item in data:
                    key = tuple(str(item.get(k, "")).lower() for k in GOODS_KEY)
                    if key in seen:
                        self.reply(400, {"error": "내용이 완전히 같은 굿즈가 있습니다: " + " / ".join(key)})
                        return
                    seen.add(key)

        try:
            if "series.json" in files:
                with open(os.path.join(self.directory, "series.json"), "r", encoding="utf-8") as f:
                    saved = json.load(f)
                files = {**files, "series.json": json_text(with_added_dates(json.loads(files["series.json"]), saved))}
            if goods is not None:
                with ids_lock:
                    registry = load_ids(self.directory)
                    files = {**files, "goods.json": json_text(with_uids(goods, registry))}
                    save_ids(self.directory, registry)

            for name, text in files.items():
                write_text(os.path.join(self.directory, name), text)
                print(f"저장: {name}")
        except Exception as e:
            # 대장(goods_ids.json)이 깨졌거나 파일을 쓰지 못한 경우. 응답 없이 끊기지 않게 알려 준다
            self.reply(500, {"error": f"저장 실패: {e}"})
            return

        self.reply(200, {"saved": list(files)})

    def upcoming_image(self, body):
        """예정 탭 사진: upcoming/ 폴더에 넣거나 지운다. 이름은 항목 id + 확장자만 받는다."""
        name = str(body.get("name", ""))
        if not re.fullmatch(r"[a-z0-9]{1,32}\.(webp|png|jpe?g)", name):
            self.reply(400, {"error": f"쓸 수 없는 파일 이름: {name}"})
            return
        folder = os.path.join(self.directory, "upcoming")
        path = os.path.join(folder, name)
        try:
            if body.get("action") == "delete":
                if os.path.exists(path):
                    os.remove(path)
                self.reply(200, {"deleted": name})
                return
            data = base64.b64decode(body.get("image", ""), validate=True)
            if not data:
                raise ValueError("빈 이미지")
            os.makedirs(folder, exist_ok=True)
            with open(path + ".tmp", "wb") as f:
                f.write(data)
            os.replace(path + ".tmp", path)
        except Exception as e:
            self.reply(400, {"error": f"사진 저장 실패: {e}"})
            return
        self.reply(200, {"saved": name})

    def character_image(self, item):
        """캐릭터 이미지 파일 경로. character 폴더의 png가 아니면 None"""
        prefix = RAW_PREFIX + "character/"
        url = item.get("charaUrl", "")
        filename = url[len(prefix):]
        if not url.startswith(prefix) or not filename.lower().endswith(".png"):
            return None
        if "/" in filename or "\\" in filename or filename.startswith("."):
            return None
        return os.path.join(self.directory, "character", filename)

    def character(self, body):
        action = body.get("action", "add")
        name = str(body.get("name", "")).strip()

        characters_file = os.path.join(self.directory, "characters.json")
        with open(characters_file, "r", encoding="utf-8", newline="") as f:
            text = f.read()

        # 한 줄에 한 명씩 적힌 모양을 그대로 두고, 해당 줄만 넣고 고치고 뺀다
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(newline)
        rows = [i for i, line in enumerate(lines) if line.strip().startswith("{")]
        try:
            items = [json.loads(lines[i].strip().rstrip(",")) for i in rows]
            if items != json.loads(text):
                raise ValueError("한 줄에 한 명 형식이 아님")
        except Exception as e:
            self.reply(500, {"error": f"characters.json 형식을 알 수 없습니다: {e}"})
            return
        names = [item.get("charaNm", "").strip() for item in items]

        image = None
        if body.get("image"):
            try:
                image = base64.b64decode(body["image"], validate=True)
            except Exception:
                image = b""
            if not image.startswith(b"\x89PNG\r\n\x1a\n"):
                self.reply(400, {"error": "PNG 이미지가 아닙니다"})
                return

        def bad_name(value):
            # 굿즈 파일명이 캐릭터_카테고리_가격 / 콤마 구분이라 이 글자들은 이름에 쓸 수 없다
            return not value or any(ch in value for ch in BAD_NAME_CHARS)

        write_image = None
        remove_image = None

        if action == "add":
            if bad_name(name):
                self.reply(400, {"error": f"쓸 수 없는 이름: '{name}'"})
                return
            if name in names:
                self.reply(400, {"error": f"이미 등록된 캐릭터: {name}"})
                return
            if image is None:
                self.reply(400, {"error": "이미지가 없습니다"})
                return

            filename = name.replace(" ", "-") + ".png"
            write_image = os.path.join(self.directory, "character", filename)
            if os.path.exists(write_image):
                self.reply(400, {"error": f"이미 있는 이미지 파일: character/{filename}"})
                return

            entry = {
                "charaId": 0,
                "charaNm": name,
                "charaUrl": RAW_PREFIX + "character/" + filename,
                "charaIsFavorite": False,
            }
            lines.insert(rows[0] if rows else 1, "  " + json.dumps(entry, ensure_ascii=False))
            result = {"added": name}

        elif action in ("update", "delete"):
            if name not in names:
                self.reply(404, {"error": f"없는 캐릭터: {name}"})
                return
            index = names.index(name)
            item = items[index]
            image_file = self.character_image(item)

            if action == "update":
                new_name = str(body.get("newName", name)).strip()
                if new_name != name:
                    if bad_name(new_name):
                        self.reply(400, {"error": f"쓸 수 없는 이름: '{new_name}'"})
                        return
                    if new_name in names:
                        self.reply(400, {"error": f"이미 등록된 캐릭터: {new_name}"})
                        return
                if image is not None:
                    # 주소가 바뀌지 않게 지금 쓰는 파일을 그대로 덮어쓴다
                    if image_file is None:
                        self.reply(400, {"error": "이 캐릭터의 이미지 경로를 알 수 없어 바꿀 수 없습니다"})
                        return
                    write_image = image_file

                item["charaNm"] = new_name
                lines[rows[index]] = "  " + json.dumps(item, ensure_ascii=False)
                result = {"updated": new_name}
            else:
                del lines[rows[index]]
                others = [other.get("charaUrl") for i, other in enumerate(items) if i != index]
                if image_file and item.get("charaUrl") not in others and os.path.isfile(image_file):
                    remove_image = image_file
                result = {"deleted": name}

        else:
            self.reply(400, {"error": f"알 수 없는 동작: {action}"})
            return

        # 마지막 줄만 쉼표가 없도록 다시 맞춘다
        rows = [i for i, line in enumerate(lines) if line.strip().startswith("{")]
        for n, i in enumerate(rows):
            lines[i] = lines[i].rstrip().rstrip(",") + ("," if n < len(rows) - 1 else "")
        text = newline.join(lines)

        try:
            json.loads(text)
        except Exception as e:
            self.reply(500, {"error": f"characters.json을 고치지 못했습니다: {e}"})
            return

        if write_image:
            os.makedirs(os.path.dirname(write_image), exist_ok=True)
            with open(write_image, "wb") as f:
                f.write(image)
            result["image"] = "character/" + os.path.basename(write_image)
        write_text(characters_file, text)
        if remove_image:
            os.remove(remove_image)
            result["removedImage"] = "character/" + os.path.basename(remove_image)

        print(f"캐릭터 {action}: {result}")
        self.reply(200, result)


    def valid_characters(self):
        with open(os.path.join(self.directory, "characters.json"), "r", encoding="utf-8") as f:
            return {item["charaNm"].strip() for item in json.load(f) if item.get("charaNm")}

    def folderless_series(self):
        """picture 폴더 없이 series.json에만 있는 시리즈의 폴더명(이름_국가_날짜)"""
        with open(os.path.join(self.directory, "series.json"), "r", encoding="utf-8") as f:
            return {
                f"{s['seriesNm']}_{s['seriesCountry']}_{s['seriesDate']}"
                for s in json.load(f) if not s["seriesUrl"].startswith(PICTURE_PREFIX)
            }

    def edit_goods(self, body):
        """굿즈 하나의 파일명(=정보)을 바꾸거나 사진을 바꾸거나 파일을 지운다"""
        action = body.get("action")
        parts = str(body.get("path", "")).split("/")
        if len(parts) != 3 or parts[1] != "goods" or any(bad_path_part(part) for part in parts):
            self.reply(400, {"error": f"굿즈 경로가 이상합니다: {body.get('path')}"})
            return
        folder, _, filename = parts
        goods_dir = os.path.join(self.directory, "picture", folder, "goods")
        old_path = os.path.join(goods_dir, filename)
        if not os.path.isfile(old_path):
            self.reply(404, {"error": f"없는 굿즈 파일: {folder}/goods/{filename} (JSON을 저장한 뒤 다시 열어 보세요)"})
            return

        if action == "delete":
            os.remove(old_path)
            print(f"굿즈 삭제: {folder}/goods/{filename}")
            self.reply(200, {"deleted": filename})
            return
        if action != "update":
            self.reply(400, {"error": f"알 수 없는 동작: {action}"})
            return

        image = None
        if body.get("image"):
            try:
                image = base64.b64decode(body["image"], validate=True)
            except Exception:
                image = b""
            if not image:
                self.reply(400, {"error": "사진을 읽지 못했습니다"})
                return
            ext = str(body.get("ext", "")).lower()
        else:
            ext = os.path.splitext(filename)[1].lower()

        content, error = goods_content({**body, "ext": ext}, self.valid_characters())
        if error:
            self.reply(400, {"error": error})
            return
        new_name = content + ext
        if new_name == filename and image is None:
            self.reply(400, {"error": "바뀐 것이 없습니다"})
            return

        # 확장자만 다른 것도 같은 굿즈로 본다. 자기 자신은 빼고 비교한다
        for name in os.listdir(goods_dir):
            if name != filename and os.path.splitext(name)[0].lower() == content.lower():
                self.reply(400, {"error": f"내용이 완전히 같은 굿즈가 이미 있습니다: {name}"})
                return

        new_path = os.path.join(goods_dir, new_name)
        try:
            if image is None:
                os.rename(old_path, new_path)
            else:
                # 새 사진을 다 쓴 뒤에 옛 파일을 지워서, 중간에 실패해도 원래 사진은 남는다
                temp_path = new_path + ".tmp"
                with open(temp_path, "wb") as f:
                    f.write(image)
                if new_name.lower() != filename.lower():
                    os.remove(old_path)
                os.replace(temp_path, new_path)
        except Exception as e:
            self.reply(500, {"error": f"파일 저장 실패: {e}"})
            return

        # 이름이 바뀌어도 같은 굿즈이므로 번호를 새 경로로 옮긴다
        if new_name != filename:
            try:
                with ids_lock:
                    registry = load_ids(self.directory)
                    uid = registry["ids"].pop(f"{folder}/goods/{filename}", None)
                    if uid:
                        registry["ids"][f"{folder}/goods/{new_name}"] = uid
                        save_ids(self.directory, registry)
            except Exception as e:
                # 파일 이름은 이미 바뀌었다. 번호를 못 옮기면 앱에서 새 굿즈로 보이므로 알려 준다
                self.reply(500, {"error": f"파일 이름은 {new_name}(으)로 바꿨지만 굿즈 번호를 옮기지 못했습니다: {e}"})
                return

        print(f"굿즈 수정: {folder}/goods/{filename} → {new_name}")
        self.reply(200, {"renamed": filename, "name": new_name})

    def edit_series(self, body):
        """시리즈의 이름·국가·날짜(=폴더명)와 대표 이미지를 바꾼다. 굿즈 번호와 JSON도 새 경로로 함께 옮긴다"""
        folder = str(body.get("folder", ""))
        name, country, date = (str(body.get(key, "")).strip() for key in ("name", "country", "date"))
        picture_dir = os.path.join(self.directory, "picture")
        old_path = os.path.join(picture_dir, folder)
        has_folder = os.path.isdir(old_path)
        if bad_path_part(folder) or folder.count("_") < 2 or not (has_folder or folder in self.folderless_series()):
            self.reply(404, {"error": f"없는 시리즈 폴더: {folder}"})
            return
        if any(bad_path_part(value) for value in (name, country, date)) or "_" in country:
            self.reply(400, {"error": "시리즈 이름·국가·날짜가 비었거나 쓸 수 없는 글자가 있습니다"})
            return
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                raise ValueError
            time.strptime(date, "%Y-%m-%d")
        except ValueError:
            self.reply(400, {"error": f"날짜가 이상합니다: {date}"})
            return

        image, ext = None, str(body.get("ext", "")).lower()
        if body.get("image"):
            try:
                image = base64.b64decode(body["image"], validate=True)
            except Exception:
                image = b""
            if not image or ext not in IMAGE_EXTS:
                self.reply(400, {"error": "대표 이미지를 읽지 못했거나 쓸 수 없는 형식입니다"})
                return

        old_name, old_country, old_date = folder.rsplit("_", 2)
        new_folder = f"{name}_{country}_{date}"
        new_path = os.path.join(picture_dir, new_folder)
        if new_folder == folder and image is None:
            self.reply(400, {"error": "바뀐 것이 없습니다"})
            return
        if os.path.exists(new_path) and not (has_folder and os.path.samefile(old_path, new_path)):
            self.reply(400, {"error": f"이미 있는 시리즈 폴더: {new_folder}"})
            return

        originals = {}
        moved = created = False
        temp_image = None
        try:
            with ids_lock:
                def read(filename):
                    with open(os.path.join(self.directory, filename), "r", encoding="utf-8", newline="") as f:
                        originals[filename] = f.read()
                    return json.loads(originals[filename])

                series, goods, registry = read("series.json"), read("goods.json"), read(IDS_FILE)
                if name != old_name:
                    if any(item["seriesNm"] == name for item in series):
                        self.reply(400, {"error": f"같은 이름의 시리즈가 이미 있습니다: {name}"})
                        return

                old_url, new_url = (PICTURE_PREFIX + value + "/" for value in (folder, new_folder))
                for item in series:
                    if (item["seriesNm"], item["seriesCountry"], item["seriesDate"]) == (old_name, old_country, old_date):
                        item.update(seriesNm=name, seriesCountry=country, seriesDate=date)
                        if image is not None:
                            item["seriesUrl"] = new_url + "mainTheme" + ext
                        elif item["seriesUrl"].startswith(old_url):
                            item["seriesUrl"] = new_url + item["seriesUrl"][len(old_url):]
                count = 0
                for item in goods:
                    if item["goodsUrl"].startswith(old_url):
                        item.update(goodsSeries=name, goodsReleaseDate=date, goodsUrl=new_url + item["goodsUrl"][len(old_url):])
                        count += 1
                registry["ids"] = {
                    (new_folder + path[len(folder):] if path.startswith(folder + "/") else path): uid
                    for path, uid in registry["ids"].items()
                }

                if not has_folder and image is not None:
                    os.mkdir(old_path)
                    has_folder = created = True
                if image is not None:
                    temp_image = os.path.join(old_path, "new-image.tmp")
                    with open(temp_image, "wb") as f:
                        f.write(image)
                if has_folder and new_folder != folder:
                    os.rename(old_path, new_path)
                    moved = True
                    if temp_image:
                        temp_image = os.path.join(new_path, "new-image.tmp")
                for filename, data in ((IDS_FILE, registry), ("goods.json", goods), ("series.json", series)):
                    write_text(os.path.join(self.directory, filename), json_text(data))
                if temp_image:
                    target = "mainTheme" + ext
                    os.replace(temp_image, os.path.join(new_path, target))
                    temp_image = None
                    for filename in os.listdir(new_path):
                        if filename.lower().startswith("maintheme") and filename.lower() != target.lower():
                            os.remove(os.path.join(new_path, filename))
        except Exception as e:
            # 일부만 바뀐 채로 남지 않게 되돌린다
            failed = []
            try:
                if temp_image and os.path.exists(temp_image):
                    os.remove(temp_image)
                if moved:
                    os.rename(new_path, old_path)
                if created:
                    os.rmdir(old_path)
                for filename, text in originals.items():
                    write_text(os.path.join(self.directory, filename), text)
            except Exception as undo:
                failed.append(str(undo))
            self.reply(500, {"error": f"시리즈 수정 실패: {e}" + (f" (되돌리기도 실패: {failed[0]})" if failed else " (원래대로 되돌렸습니다)")})
            return

        print(f"시리즈 수정: {folder} → {new_folder} (굿즈 {count}개)")
        self.reply(200, {"folder": new_folder, "name": name, "goods": count})

    def add_goods(self, raw):
        try:
            (meta_length,) = struct.unpack(">I", raw[:4])
            meta = json.loads(raw[4:4 + meta_length].decode("utf-8"))
            data = raw[4 + meta_length:]
            series = meta["series"]
            goods = meta.get("goods") or []
            main = meta.get("mainTheme")
            info = self.upload_info
            info["meta_length"] = meta_length
            info["image_bytes"] = len(data)
            info["folder"] = series.get("folder") or "_".join(str(series.get(k, "")) for k in ("name", "country", "date"))
            info["files"] = [
                f"{label}: {item.get('source', '?')} → {item.get('size')} bytes"
                for label, item in ([("대표", main)] if main else []) + [("굿즈", g) for g in goods]
            ]
            info["declared_bytes"] = sum(int(item.get("size") or 0) for item in ([main] if main else []) + goods)
        except Exception as e:
            self.reply(400, {"error": f"요청 오류: {e}"})
            return

        picture_dir = os.path.join(self.directory, "picture")

        # 시리즈: 기존 폴더에 추가하거나, 새 폴더(시리즈명_국가_날짜)를 만든다
        is_new = not series.get("folder")
        if is_new:
            name = str(series.get("name", "")).strip()
            country = str(series.get("country", "")).strip()
            date = str(series.get("date", "")).strip()
            if bad_path_part(name) or bad_path_part(country) or bad_path_part(date) or "_" in country or "_" in date:
                self.reply(400, {"error": "시리즈 이름·국가·날짜에 쓸 수 없는 글자가 있습니다"})
                return
            folder = f"{name}_{country}_{date}"
            if os.path.exists(os.path.join(picture_dir, folder)):
                self.reply(400, {"error": f"이미 있는 시리즈 폴더: {folder}"})
                return
            if not main:
                self.reply(400, {"error": "새 시리즈는 대표 이미지가 필요합니다"})
                return
        else:
            folder = str(series["folder"])
            if bad_path_part(folder):
                self.reply(400, {"error": f"없는 시리즈 폴더: {folder}"})
                return
            if not os.path.isdir(os.path.join(picture_dir, folder)):
                # PV 캠페인처럼 폴더 없이 series.json에만 있는 시리즈는 첫 굿즈를 넣을 때 폴더를 만든다
                if folder not in self.folderless_series():
                    self.reply(400, {"error": f"없는 시리즈 폴더: {folder}"})
                    return
                is_new = True
            main = None

        if not goods:
            self.reply(400, {"error": "굿즈가 없습니다"})
            return

        valid_characters = self.valid_characters()
        folder_path = os.path.join(picture_dir, folder)
        goods_dir = os.path.join(folder_path, "goods")
        files = []  # (저장 경로, 크기)

        if main:
            ext = str(main.get("ext", "")).lower()
            if ext not in IMAGE_EXTS:
                self.reply(400, {"error": f"대표 이미지 형식을 쓸 수 없습니다: {ext}"})
                return
            files.append((os.path.join(folder_path, "mainTheme" + ext), int(main["size"])))

        # 확장자만 다른 것도 같은 굿즈로 본다
        seen = set()
        existing = set()
        if os.path.isdir(goods_dir):
            existing = {os.path.splitext(name)[0].lower() for name in os.listdir(goods_dir)}
        for item in goods:
            content, error = goods_content(item, valid_characters)
            if error:
                self.reply(400, {"error": error})
                return
            filename = content + str(item.get("ext", "")).lower()
            if content.lower() in seen or content.lower() in existing:
                self.reply(400, {"error": f"내용이 완전히 같은 굿즈가 이미 있습니다: {content}"})
                return
            seen.add(content.lower())
            files.append((os.path.join(goods_dir, filename), int(item["size"])))

        if sum(size for _, size in files) != len(data) or any(size <= 0 for _, size in files):
            zero = [name for name, size in files if size <= 0]
            detail = f"적힌 크기 합 {sum(size for _, size in files)} / 받은 크기 {len(data)}"
            if zero:
                detail += f", 0바이트: {', '.join(os.path.basename(name) for name in zero)}"
            self.reply(400, {"error": f"이미지 크기가 맞지 않습니다 ({detail}). 자세한 내용은 {ERROR_LOG}"})
            return

        # 전부 확인한 뒤에 쓴다. 쓰다가 실패하면 이번에 만든 것은 지운다
        written = []
        try:
            os.makedirs(goods_dir, exist_ok=True)
            offset = 0
            for file_path, size in files:
                with open(file_path, "xb") as f:
                    f.write(data[offset:offset + size])
                written.append(file_path)
                offset += size
        except Exception as e:
            for file_path in written:
                os.remove(file_path)
            if is_new:
                for directory in (goods_dir, folder_path):
                    if os.path.isdir(directory) and not os.listdir(directory):
                        os.rmdir(directory)
            self.reply(500, {"error": f"파일 저장 실패: {e}"})
            return

        print(f"굿즈 추가: {folder} ({len(goods)}개)")
        self.reply(200, {"folder": folder, "created": is_new, "goods": len(goods)})

    def git(self, *args, split=False):
        # 창 없이 실행하고, 로그인 입력을 기다리며 멈추지 않게 한다
        result = subprocess.run(
            [GIT, "-c", "core.quotepath=false", "-c", "core.longpaths=true", *args],
            cwd=self.directory,
            capture_output=True,
            timeout=900,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = result.stdout.decode("utf-8", "replace")
        err = result.stderr.decode("utf-8", "replace")
        if split:
            return result.returncode, out, err
        return result.returncode, out + err

    def git_status(self):
        try:
            # 오류 메시지가 파일 목록에 섞이면 가짜 항목(예: "ture/…")이 생기므로 따로 받는다
            code, out, err = self.git("status", "--porcelain=v1", "-z", "--untracked-files=all", split=True)
            problems = [line for line in err.splitlines() if line.strip() and not line.startswith("warning:")]
            if code != 0 or problems:
                raise RuntimeError("\n".join(problems) or out.strip())
            _, branch = self.git("rev-parse", "--abbrev-ref", "HEAD")
            ahead_code, ahead = self.git("rev-list", "--count", "@{u}..HEAD")
        except Exception as e:
            self.reply(500, {"error": f"git 상태를 읽지 못했습니다: {e}"})
            return

        changes = []
        parts = out.split("\0")
        i = 0
        while i < len(parts):
            entry = parts[i]
            i += 1
            if len(entry) < 4:
                continue
            code, file_path = entry[:2], entry[3:]
            if "R" in code or "C" in code:
                i += 1  # 이름이 바뀐 파일은 원래 경로가 한 칸 더 온다
            if code == "??" or "A" in code:
                kind = "added"
            elif "D" in code:
                kind = "deleted"
            else:
                kind = "modified"
            changes.append({"kind": kind, "path": file_path})

        self.reply(200, {
            "branch": branch.strip(),
            "ahead": int(ahead.strip()) if ahead_code == 0 else None,
            "changes": changes,
        })

    def i18n_status(self):
        """번역 탭: 지금 번역표 전체와, 데이터에서 아직 번역이 안 된 값(추천 포함)."""
        try:
            with i18n_lock:
                tables = i18n_build.load()
                missing = i18n_build.find_missing(tables)
        except Exception as e:
            self.reply(500, {"error": f"번역표를 읽지 못했습니다: {e}"})
            return
        # 빠진 캐릭터는 encore API 공식 이름을 추천으로 채운다
        official = encore_names() if any(m["section"] == "chara" for m in missing) else {}
        for m in missing:
            if m["section"] == "chara" and m["ko"] in official and all(official[m["ko"]]):
                en, ja, zh = official[m["ko"]]
                m["suggest"] = {"en": en, "ja": ja, "zh": zh}
                m["sample"] = "encore.moe 공식 이름"
        entries = {}
        for section in i18n_build.SECTIONS:
            entries[section] = {ko: [tables[l][section].get(ko, "") for l in i18n_build.LANGS] for ko in tables["en"][section]}
        self.reply(200, {"entries": entries, "missing": missing, "sections": i18n_build.SECTIONS})

    def i18n_save(self, body):
        """번역 넣기/고치기: {entries: [{section, ko, en, ja, zh}]} → source.txt 에 적고 en/ja/zh.json 을 다시 만든다."""
        entries = body.get("entries") if isinstance(body, dict) else None
        if not isinstance(entries, list) or not entries:
            self.reply(400, {"error": "저장할 번역이 없습니다"})
            return
        try:
            with i18n_lock:
                i18n_build.upsert([dict(e) for e in entries])
                version = i18n_build.write_tables()
                i18n_build.write_app_files()
                missing = i18n_build.find_missing()
        except Exception as e:
            self.reply(400, {"error": str(e)})
            return
        print(f"번역 저장: {len(entries)}개 (version {version})")
        self.reply(200, {"saved": len(entries), "version": version, "missing": missing})

    def i18n_goods_rows(self, uids=None, query=""):
        """굿즈별 번역 행: 표로 만든 번역(언어별 [종류, 메모, 가격])과 굿즈별 예외."""
        with i18n_lock:
            files = i18n_build.build_app_files()
            overrides = i18n_build.load_overrides()
        with open(os.path.join(self.directory, "goods.json"), encoding="utf-8") as f:
            goods = json.load(f)
        words = [w for w in query.lower().split() if w]
        rows = []
        for g in goods:
            uid = str(g.get("goodsUid") or "")
            if not uid:
                continue
            if uids is not None and uid not in uids:
                continue
            langs = {}
            for lang in i18n_build.APP_LANGS:
                langs[lang] = {
                    "value": files[f"goods_{lang}.json"]["goods"].get(uid, ["", "", ""]),
                    "override": overrides.get(uid, {}).get(lang, {}),
                }
            if words:
                hay = " ".join([uid, g.get("goodsSeries", ""), g.get("goodsChara", ""), g.get("goodsCategory", ""),
                                g.get("goodsMemo", ""), g.get("goodsPrice", "")] +
                               [v for l in langs.values() for v in l["value"]]).lower()
                if not all(w in hay for w in words):
                    continue
            rows.append({"uid": uid, "series": g.get("goodsSeries", ""), "chara": g.get("goodsChara", ""),
                         "img": g.get("goodsUrl", ""), "ko": [g.get("goodsCategory", ""), g.get("goodsMemo", ""), g.get("goodsPrice", "")],
                         "langs": langs})
            if len(rows) >= 60:
                break
        return rows

    def i18n_goods_search(self, query):
        """번역 탭 '굿즈별 번역': 굿즈 번호·시리즈·캐릭터·종류·메모·가격(어느 언어로든)으로 찾는다."""
        try:
            rows = self.i18n_goods_rows(query=query) if query.strip() else []
            overridden = len(i18n_build.load_overrides())
        except Exception as e:
            self.reply(500, {"error": f"굿즈 번역을 읽지 못했습니다: {e}"})
            return
        self.reply(200, {"rows": rows, "overridden": overridden})

    def i18n_goods_save(self, body):
        """굿즈 하나의 예외 번역 저장: {uid, overrides: {언어: {category, memo, price}}} → goods_override.json, 앱 번역 파일 다시 만들기.
        표 번역과 같은 값·빈 칸은 예외로 남기지 않는다(표 번역을 고치면 따라가게)."""
        uid = str(body.get("uid", "")).strip() if isinstance(body, dict) else ""
        given = body.get("overrides") if isinstance(body, dict) else None
        if not uid.isdigit() or not isinstance(given, dict):
            self.reply(400, {"error": "굿즈 번호와 번역이 필요합니다"})
            return
        try:
            with i18n_lock:
                data = i18n_build.load_overrides()
                data[uid] = given
                # 예외를 빼고 만든 표 번역과 같으면 예외로 두지 않는다
                without = dict(data)
                without.pop(uid, None)
                i18n_build.save_overrides(without)
                base = i18n_build.build_app_files()
                clean = {}
                for lang, fields in given.items():
                    row = base.get(f"goods_{lang}.json", {}).get("goods", {}).get(uid, ["", "", ""])
                    fs = {k: str(v).strip() for k, v in (fields or {}).items()
                          if k in i18n_build.GOODS_FIELDS and str(v).strip() and str(v).strip() != row[i18n_build.GOODS_FIELDS.index(k)]}
                    if fs:
                        clean[lang] = fs
                if clean:
                    without[uid] = clean
                i18n_build.save_overrides(without)
                changed = i18n_build.write_app_files()
            rows = self.i18n_goods_rows(uids={uid})
        except Exception as e:
            self.reply(400, {"error": str(e)})
            return
        print(f"굿즈 번역 저장: {uid} ({', '.join(changed) or '바뀐 파일 없음'})")
        self.reply(200, {"row": rows[0] if rows else None, "changed": changed})

    def git_push(self, body):
        message = str(body.get("message", "")).strip()
        if not message:
            self.reply(400, {"error": "커밋 메시지가 없습니다"})
            return

        log = []

        def run(*args):
            code, out = self.git(*args)
            log.append("$ git " + " ".join(args) + "\n" + out.strip())
            return code

        try:
            # exe로 만든 goods.json을 복사해 넣었으면 번호가 빠져 있으니, 올리기 전에 대장에서 채운다
            goods_path = os.path.join(self.directory, "goods.json")
            with ids_lock:
                with open(goods_path, "r", encoding="utf-8") as f:
                    goods = json.load(f)
                if not goods:
                    raise RuntimeError("goods.json이 비어 있어 올리지 않았습니다")
                if any(not item.get("goodsUid") for item in goods):
                    registry = load_ids(self.directory)
                    text = json_text(with_uids(goods, registry))
                    save_ids(self.directory, registry)
                    write_text(goods_path, text)
                    log.append("goods.json에 빠진 굿즈 번호를 채웠습니다")
                # series.json에 직접 적어 넣은 시리즈는 추가일이 빠져 있으니 오늘로 채운다
                series_path = os.path.join(self.directory, "series.json")
                with open(series_path, "r", encoding="utf-8") as f:
                    series = json.load(f)
                missing = sum(1 for item in series if not item.get("seriesAdded"))
                if missing:
                    write_text(series_path, json_text(with_added_dates(series, series)))
                    log.append(f"series.json에 빠진 추가일 {missing}개를 오늘로 채웠습니다")
            # 번역 원본(source.txt)을 직접 고쳤어도 올리는 번역표가 원본과 같도록 다시 만든다
            with i18n_lock:
                i18n_build.write_tables()
                app_files = i18n_build.write_app_files()
                untranslated = len(i18n_build.find_missing())
            if app_files:
                log.append("앱 번역 파일을 다시 만들었습니다: " + ", ".join(app_files))
            log.append("번역표(i18n/en·ja·zh.json)를 다시 만들었습니다" + (f" · 번역 안 된 값 {untranslated}개" if untranslated else ""))
            # 목록용 썸네일(thumb/)을 사진에 맞춘다. 사진을 고쳤는데 썸네일이 낡으면 앱 목록에 옛 사진이 보인다
            with thumbs_lock:
                failed = []
                made, removed = thumbs.sync(self.directory, log=failed.append)
            log.append(f"썸네일: 새로 만듦 {made}개 · 지움 {removed}개" + ("\n" + "\n".join(failed) if failed else ""))
            if run("add", "-A") != 0:
                raise RuntimeError("git add 실패")
            # 올릴 변경이 있을 때만 커밋한다 (지난번에 커밋만 되고 푸시가 실패했으면 푸시만)
            staged, _ = self.git("diff", "--cached", "--quiet")
            if staged != 0 and run("commit", "-q", "-m", message) != 0:
                raise RuntimeError("git commit 실패")
            if run("push") != 0:
                raise RuntimeError("git push 실패")
        except Exception as e:
            self.reply(500, {"error": str(e), "log": "\n\n".join(log)})
            return

        print(f"푸시: {message}")
        self.reply(200, {"pushed": True, "log": "\n\n".join(log)})


if __name__ == "__main__":

    # pythonw로 창 없이 실행하면 출력할 곳이 없어서 요청 로그에서 오류가 난다
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

    args = [a for a in sys.argv[1:] if not a.startswith("--")]

    port = int(args[0]) if len(args) > 0 else 8765
    root_dir = os.path.abspath(args[1]) if len(args) > 1 else os.path.dirname(os.path.abspath(sys.argv[0]))

    if not os.path.isdir(os.path.join(root_dir, "picture")):
        print(f"폴더 없음: {os.path.join(root_dir, 'picture')}")
        sys.exit(1)

    url = f"http://127.0.0.1:{port}"

    # 이미 켜져 있으면 페이지만 연다 (Windows는 같은 포트에 두 번 열려도 오류가 안 나서 직접 확인)
    with socket.socket() as probe:
        probe.settimeout(0.5)
        running = probe.connect_ex(("127.0.0.1", port)) == 0

    if running:
        print(f"이미 실행 중: {url}")
        if "--no-open" not in sys.argv:
            webbrowser.open(url)
        sys.exit(0)

    server = ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, directory=root_dir))

    print("=" * 60)
    print(f"프로젝트 폴더: {root_dir}")
    print(f"주소: {url}")
    print("종료: Ctrl+C")
    print("=" * 60)

    if "--no-open" not in sys.argv:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료")
