"""굿즈 사진 썸네일(목록용 작은 사진) 만들기

picture/ 아래 사진마다 thumb/ 아래 같은 경로에 긴 변 MAX_SIDE 이하 WebP 를 둔다.
    picture/시리즈폴더/goods/굿즈.png  →  thumb/시리즈폴더/goods/굿즈.webp
    picture/시리즈폴더/mainTheme.webp →  thumb/시리즈폴더/mainTheme.webp

앱은 목록·카드처럼 작게 그리는 사진을 이 썸네일로 받고(원본은 크게 볼 때만), 썸네일이 없으면 원본으로 받는다.
그래서 사진을 고치거나 지웠는데 썸네일이 그대로면 목록에 옛 사진이 보인다. 올리기 탭이 푸시 전에 sync() 로 맞춘다.

- 원본 내용이 바뀌었는지는 thumb/index.json 에 적어 둔 원본 해시로 판단한다(파일 시각은 git 이 바꿔 버려서 믿지 않는다).
- 원본이 없어진 썸네일은 지운다.
- 원본이 이미 작은 WebP 라 다시 만든 것보다 작으면 원본을 그대로 복사한다.

사용법:
    python thumbs.py          # 모자라거나 낡은 썸네일만 만든다
    python thumbs.py --all    # 전부 다시 만든다(크기·품질을 바꿨을 때)
"""

import hashlib
import io
import json
import os
import sys

MAX_SIDE = 720
QUALITY = 75
PICTURE_DIR = "picture"
THUMB_DIR = "thumb"
INDEX_FILE = "index.json"
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif")


def _image_module():
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise RuntimeError("썸네일을 만들려면 Pillow 가 필요합니다: pip install pillow")
    # 아주 큰 배너(1억 화소 넘는 것)도 있다. 우리 저장소 사진이라 그대로 연다
    Image.MAX_IMAGE_PIXELS = None
    return Image, ImageOps


def _digest(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def thumb_rel(rel):
    """picture 기준 상대 경로 → thumb 기준 상대 경로(확장자는 .webp)"""
    return os.path.splitext(rel)[0] + ".webp"


def make_thumb(source):
    """원본 경로 → 썸네일 WebP 바이트"""
    Image, ImageOps = _image_module()
    with Image.open(source) as im:
        im.seek(0)  # 움직이는 GIF·WebP 는 첫 장면만
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P", "PA") or "transparency" in im.info else "RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "WEBP", quality=QUALITY, method=6)
        data = out.getvalue()
    # 원본이 이미 작은 WebP 면 다시 줄인 것보다 작을 수 있다. 그때는 원본을 그대로 쓴다
    if source.lower().endswith(".webp") and os.path.getsize(source) <= len(data):
        with Image.open(source) as original:
            if max(original.size) <= MAX_SIDE and not getattr(original, "is_animated", False):
                with open(source, "rb") as f:
                    return f.read()
    return data


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)


def sync(root, rebuild=False, log=print):
    """썸네일을 원본에 맞춘다. (만든 수, 지운 수). 못 만든 사진은 log 로 알린다."""
    picture_root = os.path.join(root, PICTURE_DIR)
    thumb_root = os.path.join(root, THUMB_DIR)
    index_path = os.path.join(thumb_root, INDEX_FILE)
    index = {}
    if not rebuild and os.path.isfile(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            index = json.load(f)

    sources = {}
    for directory, _, names in os.walk(picture_root):
        for name in names:
            if name.lower().endswith(IMAGE_EXTS):
                rel = os.path.relpath(os.path.join(directory, name), picture_root).replace(os.sep, "/")
                sources[thumb_rel(rel)] = rel

    made = 0
    new_index = {}
    for target, rel in sorted(sources.items()):
        source = os.path.join(picture_root, rel)
        digest = _digest(source)
        path = os.path.join(thumb_root, target)
        if index.get(target) != digest or not os.path.isfile(path):
            try:
                _write(path, make_thumb(source))
            except RuntimeError:
                raise
            except Exception as e:
                # 못 여는 사진은 썸네일 없이 둔다(앱이 원본을 받는다). 다음에 다시 시도하게 기록하지 않는다
                log(f"썸네일 실패: {rel} ({e})")
                if os.path.isfile(path):
                    os.remove(path)
                continue
            made += 1
            if made % 500 == 0:
                print(f"썸네일 {made}개 만듦…")
        new_index[target] = digest

    removed = 0
    if os.path.isdir(thumb_root):
        for directory, _, names in os.walk(thumb_root, topdown=False):
            for name in names:
                path = os.path.join(directory, name)
                rel = os.path.relpath(path, thumb_root).replace(os.sep, "/")
                if rel == INDEX_FILE:
                    continue
                if rel not in new_index:
                    os.remove(path)
                    removed += 1
            if directory != thumb_root and not os.listdir(directory):
                os.rmdir(directory)

    os.makedirs(thumb_root, exist_ok=True)
    text = json.dumps(new_index, ensure_ascii=False, indent=0, sort_keys=True)
    old = None
    if os.path.isfile(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            old = f.read()
    if text != old:
        with open(index_path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(index_path + ".tmp", index_path)
    return made, removed


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    made, removed = sync(here, rebuild="--all" in sys.argv)
    print(f"썸네일 만듦 {made}개 · 지움 {removed}개")
