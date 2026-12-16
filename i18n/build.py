"""
i18n/source.txt → i18n/en.json, ja.json, zh.json (앱·웹이 받아 쓰는 데이터 번역표).

실행: python i18n/build.py          (wuwa-goods-data 폴더에서)
      python i18n/build.py --report (번역이 안 된 값을 보여 준다)
관리자 페이지(serve.py)의 번역 탭도 이 파일의 함수를 쓴다: load / upsert / write_tables / find_missing.

json 형식: { "version": 날짜숫자, "chara": {}, "country": {}, "series": {}, "category": {},
            "memo": {}, "price": {}, "word": {} }
앱(DataTr.kt)·웹은 메모·가격·종류가 통째로 없으면 word + memo + category + chara 를 긴 낱말부터 맞춰 바꾼다.
아래 segment() 는 그 규칙을 그대로 옮긴 것이라 검사 결과가 앱에서 보이는 것과 같다.

3.6 앱부터는 아래 파일을 받는다(앱이 실시간으로 쪼개 번역하지 않게 여기서 미리 다 번역해 둔다).
  names_<언어>.json : 이름 번역. { "version", "chara", "country", "series", "category", "memo", "price" }
                     데이터에 있는 시리즈·종류·메모·가격은 모두 통째로 번역해 넣는다(규칙·쪼개기 결과 포함).
  goods_<언어>.json : 굿즈별 번역. { "version", "goods": { "<goodsUid>": ["종류", "메모", "가격"] } }
                     앱은 이 값을 DB 번역 칸에 넣어 그대로 보여 주고 검색한다.
  언어는 ko·en·ja·zh. 한국어는 원래 값 그대로(한국어 표시만 따로 고치고 싶으면 굿즈별 예외에 적는다).
  goods_override.json : 굿즈별 예외 번역(관리자 페이지에서 고친다). { "<goodsUid>": { "<언어>": { "category", "memo", "price" } } }
                        여기 적은 칸은 표로 만든 번역 대신 쓴다. 예: 한글은 'sd세트' 그대로, 일본어만 'セセット'.
예전 앱(3.5 까지)이 받는 en/ja/zh.json 도 계속 만든다.
"""
import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SOURCE = os.path.join(HERE, "source.txt")
PV_CAMPAIGNS = os.path.join(ROOT, "pv_campaigns.json")
LANGS = ["en", "ja", "zh"]
SECTIONS = ["chara", "country", "series", "category", "memo", "price", "word"]
VERSION_SERIES = re.compile(r"^[\d.~&]+버전$")
PRICE_NUMBER = re.compile(r"^[\d.,~\s]+")
MAN_WON = re.compile(r"(\d+)만원")


def load():
    """source.txt → {lang: {section: {한국어: 번역}}}"""
    tables = {lang: {s: {} for s in SECTIONS} for lang in LANGS}
    section = None
    errors = []
    with open(SOURCE, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#"):
                continue
            m = re.fullmatch(r"\[(\w+)\]", line.strip())
            if m:
                section = m.group(1)
                if section not in SECTIONS:
                    errors.append(f"{n}: 모르는 구역 {section}")
                continue
            cols = [c.strip() for c in line.split("|")]
            if len(cols) != 4:
                errors.append(f"{n}: 칸이 {len(cols)}개 — {line}")
                continue
            for lang, text in zip(LANGS, cols[1:]):
                tables[lang][section][cols[0]] = text
    if errors:
        raise ValueError("\n".join(errors))
    if os.path.exists(PV_CAMPAIGNS):
        with open(PV_CAMPAIGNS, encoding="utf-8") as f:
            campaigns = json.load(f)
        suffixes = {"en": "PV Campaign", "ja": "PVキャンペーン", "zh": "PV宣传活动"}
        for campaign in campaigns:
            name = campaign["name"]
            for lang in LANGS:
                translated_name = tables[lang]["chara"].get(name)
                if translated_name:
                    separator = " " if lang == "en" else ""
                    tables[lang]["series"].setdefault(
                        f"{name} pv 캠페인", f"{translated_name}{separator}{suffixes[lang]}"
                    )
    return tables


def upsert(entries):
    """entries: [{section, ko, en, ja, zh}] 를 source.txt 에 넣는다. 같은 구역에 같은 한국어가 있으면 바꾼다."""
    for e in entries:
        if e.get("section") not in SECTIONS:
            raise ValueError(f"모르는 구역: {e.get('section')}")
        for k in ("ko", "en", "ja", "zh"):
            v = str(e.get(k, "")).strip()
            if not v:
                raise ValueError(f"'{e.get('ko', '')}' 의 {k} 칸이 비어 있습니다")
            if "|" in v or "\n" in v:
                raise ValueError(f"'{v}' 에는 | 나 줄바꿈을 쓸 수 없습니다")
            e[k] = v
    with open(SOURCE, encoding="utf-8") as f:
        lines = f.read().split("\n")
    for e in entries:
        row = f"{e['ko']} | {e['en']} | {e['ja']} | {e['zh']}"
        header = f"[{e['section']}]"
        if header not in [l.strip() for l in lines]:
            lines += ["", header]
        start = next(i for i, l in enumerate(lines) if l.strip() == header)
        end = next((i for i in range(start + 1, len(lines)) if re.fullmatch(r"\[\w+\]", lines[i].strip())), len(lines))
        found = next((i for i in range(start + 1, end) if lines[i].split("|")[0].strip() == e["ko"] and "|" in lines[i]), None)
        if found is not None:
            lines[found] = row
        else:
            # 구역 끝의 빈 줄 앞에 넣는다
            at = end
            while at > start + 1 and not lines[at - 1].strip():
                at -= 1
            lines.insert(at, row)
    with open(SOURCE, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))


def write_tables():
    """번역표 3개를 만든다. 내용이 그대로면 파일도 버전도 그대로 둔다(앱이 괜히 다시 받지 않게)."""
    tables = load()
    current = {}
    for lang in LANGS:
        try:
            with open(os.path.join(HERE, f"{lang}.json"), encoding="utf-8") as f:
                current[lang] = json.load(f)
        except Exception:
            current[lang] = None
    if all(current[l] is not None and {k: v for k, v in current[l].items() if k != "version"} == tables[l] for l in LANGS):
        return current[LANGS[0]].get("version", 0)
    version = int(datetime.datetime.now().strftime("%Y%m%d%H%M"))
    for lang in LANGS:
        data = {"version": version}
        data.update(tables[lang])
        with open(os.path.join(HERE, f"{lang}.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    return version


def segment_dict(t):
    d = {}
    for name in ("chara", "category", "memo", "word"):
        d.update(t[name])
    return d


def segment(value, d, spaced):
    max_len = max((len(k) for k in d), default=0)
    out = []
    i = 0
    last_token = False
    while i < len(value):
        hit = None
        for ln in range(min(max_len, len(value) - i), 0, -1):
            if value[i:i + ln] in d:
                hit = value[i:i + ln]
                break
        if hit:
            if spaced and out and not out[-1].endswith((" ", "(", "-", "/", "+")):
                out.append(" ")
            out.append(d[hit])
            i += len(hit)
            last_token = True
        else:
            c = value[i]
            if spaced and last_token and not c.isspace() and c not in ")-,/+":
                out.append(" ")
            out.append(c)
            last_token = False
            i += 1
    return "".join(out)


def _read(name):
    p = os.path.join(ROOT, name)
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def find_missing(tables=None):
    """
    데이터(characters / series / goods.json)에서 번역이 안 된 값을 찾는다.
    돌려주는 항목: {section, ko, count, sample, suggest: {en, ja, zh}}
      - chara: 표에 없는 캐릭터 이름
      - series: 표에 없고 버전 규칙에도 안 맞는 시리즈 이름
      - category: 표에 없고 낱말로 쪼개도 한글이 남는 종류
      - word: 메모·가격·종류를 쪼갠 뒤에도 남는 한글 조각(새 낱말)
    suggest 는 이미 있는 낱말로 쪼개 만든 추천(한글이 남으면 비운다).
    """
    tables = tables or load()
    en = tables["en"]
    dicts = {lang: segment_dict(tables[lang]) for lang in LANGS}
    hangul = re.compile(r"[가-힣]+")
    out = {}

    def add(section, ko, sample=""):
        if not hangul.search(ko):  # 영문·숫자만인 이름은 그대로 보여도 된다
            return
        key = (section, ko)
        if key not in out:
            suggest = {}
            for lang in LANGS:
                s = segment(ko, dicts[lang], lang == "en")
                suggest[lang] = "" if hangul.search(s) else s
            out[key] = {"section": section, "ko": ko, "count": 0, "sample": sample, "suggest": suggest}
        out[key]["count"] += 1

    for c in _read("characters.json"):
        name = c.get("charaNm", "").strip()
        if name and name not in en["chara"]:
            add("chara", name)
    goods = _read("goods.json")
    for g in goods:
        for name in (g.get("goodsChara") or "").split(","):
            name = name.strip()
            if name and name not in en["chara"]:
                add("chara", name, g.get("goodsSeries", ""))
    for s in _read("series.json"):
        name = s.get("seriesNm", "").strip()
        if name and name not in en["series"] and not VERSION_SERIES.match(name):
            add("series", name)
        country = s.get("seriesCountry", "").strip()
        if country and country not in en["country"]:
            add("country", country, name)
    d = dicts["en"]
    for g in goods:
        sample = f"{g.get('goodsSeries', '')} · {g.get('goodsChara', '')}"
        cat = (g.get("goodsCategory") or "").strip()
        if cat and cat not in en["category"] and hangul.search(segment(cat, d, True)):
            add("category", cat, sample)
        memo = (g.get("goodsMemo") or "").strip()
        if memo and memo not in en["memo"]:
            for frag in hangul.findall(segment(memo, d, True)):
                add("word", frag, f"메모: {memo}")
        price = (g.get("goodsPrice") or "").strip()
        if price and price not in en["price"]:
            rest = PRICE_NUMBER.sub("", MAN_WON.sub(lambda m: m.group(1) + "0000원", price)).strip()
            if rest and rest not in en["price"]:
                for frag in hangul.findall(segment(rest, d, True)):
                    add("word", frag, f"가격: {price}")
    # 캐릭터 이름이 번역되면 같이 풀리는 조각은 낱말 목록에서 뺀다
    charas = {ko for (sec, ko) in out if sec == "chara"}
    for key in [k for k in out if k[0] == "word" and k[1] in charas]:
        del out[key]
    order = {s: i for i, s in enumerate(SECTIONS)}
    return sorted(out.values(), key=lambda x: (order[x["section"]], -x["count"], x["ko"]))


APP_LANGS = ["ko", "en", "ja", "zh"]
GOODS_FIELDS = ["category", "memo", "price"]
OVERRIDE = os.path.join(HERE, "goods_override.json")
PRICE_SPLIT = re.compile(r"^([\d.,~\s]+)(.*)$")
VERSION_SERIES_NUM = re.compile(r"^([\d.~&]+)버전$")


def load_overrides():
    """goods_override.json → {uid(str): {lang: {field: 값}}}"""
    if not os.path.exists(OVERRIDE):
        return {}
    with open(OVERRIDE, encoding="utf-8") as f:
        return json.load(f)


def save_overrides(data):
    """빈 칸·빈 언어·빈 굿즈는 지우고 저장한다."""
    clean = {}
    for uid, langs in data.items():
        ls = {}
        for lang, fields in (langs or {}).items():
            if lang not in APP_LANGS:
                raise ValueError(f"모르는 언어: {lang}")
            fs = {}
            for k, v in (fields or {}).items():
                if k not in GOODS_FIELDS:
                    raise ValueError(f"모르는 칸: {k}")
                v = str(v).strip()
                if "\n" in v:
                    raise ValueError(f"'{v}' 에는 줄바꿈을 쓸 수 없습니다")
                if v:
                    fs[k] = v
            if fs:
                ls[lang] = fs
        if ls:
            clean[str(uid)] = ls
    with open(OVERRIDE, "w", encoding="utf-8", newline="\n") as f:
        json.dump(dict(sorted(clean.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)), f, ensure_ascii=False, indent=1)


class Translator:
    """표 하나(언어 하나)로 데이터 값을 번역한다. 3.5 까지 앱(DataTr.kt)이 하던 규칙을 그대로 옮겼다."""

    def __init__(self, t, lang):
        self.t = t
        self.lang = lang
        self.d = segment_dict(t) if t else {}
        self.spaced = lang == "en"
        self.cache = {}

    def seg(self, v):
        if v not in self.cache:
            self.cache[v] = segment(v, self.d, self.spaced)
        return self.cache[v]

    def series(self, v):
        if not v or self.t is None:
            return v
        if v in self.t["series"]:
            return self.t["series"][v]
        m = VERSION_SERIES_NUM.match(v)
        if m:
            n = m.group(1)
            return {"ja": f"Ver.{n}", "zh": f"{n}版本"}.get(self.lang, f"Ver. {n}")
        return v

    def category(self, v):
        if not v or self.t is None:
            return v
        return self.t["category"].get(v) or self.seg(v)

    def memo(self, v):
        if not v or self.t is None:
            return v
        return self.t["memo"].get(v) or self.seg(v)

    def price(self, v):
        if not v or self.t is None:
            return v
        if v in self.t["price"]:
            return self.t["price"][v]
        w = MAN_WON.sub(lambda m: f"{int(m.group(1)) * 10000:,}원", v.strip())
        m = PRICE_SPLIT.match(w)
        if m:
            number, unit = m.group(1).strip(), m.group(2).strip()
            if not unit:
                return w
            u = self.t["price"].get(unit)
            if u is not None:
                return u.replace("%s", number) if "%s" in u else f"{number} {u}"
        return self.seg(w)


def build_app_files(tables=None):
    """names_<언어>.json · goods_<언어>.json 내용을 만든다(쓰지는 않는다). {파일 이름: 내용(version 빼고)}"""
    tables = tables or load()
    goods = _read("goods.json")
    series_names = sorted({(s.get("seriesNm") or "").strip() for s in _read("series.json")} |
                          {(g.get("goodsSeries") or "").strip() for g in goods} - {""})
    overrides = load_overrides()
    out = {}
    for lang in APP_LANGS:
        t = tables.get(lang)
        tr = Translator(t, lang)
        if t is None:  # 한국어: 이름은 원래 값 그대로(앱이 이름표를 그대로 보여 준다)
            names = {k: {} for k in ("chara", "country", "series", "category", "memo", "price")}
        else:
            names = {
                "chara": dict(t["chara"]),
                "country": dict(t["country"]),
                "series": {n: tr.series(n) for n in series_names},
                "category": dict(t["category"]),
                "memo": dict(t["memo"]),
                # 가격 단위(위안·엔 …)는 앱이 사용자가 적은 가격에도 쓰므로 그대로 둔다
                "price": dict(t["price"]),
            }
            for g in goods:
                for key, fn in (("category", tr.category), ("memo", tr.memo), ("price", tr.price)):
                    v = (g.get("goods" + key.capitalize()) or "").strip()
                    if v and v not in names[key]:
                        names[key][v] = fn(v)
            names["series"] = {k: v for k, v in names["series"].items() if v != k}
        goods_tr = {}
        for g in goods:
            uid = g.get("goodsUid")
            if not uid:
                continue
            row = [tr.category((g.get("goodsCategory") or "").strip()),
                   tr.memo((g.get("goodsMemo") or "").strip()),
                   tr.price((g.get("goodsPrice") or "").strip())]
            for i, field in enumerate(GOODS_FIELDS):
                o = overrides.get(str(uid), {}).get(lang, {}).get(field)
                if o:
                    row[i] = o
            goods_tr[str(uid)] = row
        out[f"names_{lang}.json"] = {k: dict(sorted(v.items())) for k, v in names.items()}
        out[f"goods_{lang}.json"] = {"goods": goods_tr}
    return out


def write_app_files(tables=None):
    """앱이 받는 파일을 쓴다. 내용이 그대로면 파일도 버전도 그대로 둔다. 바뀐 파일 이름 목록을 돌려준다."""
    files = build_app_files(tables)
    version = int(datetime.datetime.now().strftime("%Y%m%d%H%M"))
    changed = []
    for name, content in files.items():
        path = os.path.join(HERE, name)
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = None
        if old is not None and {k: v for k, v in old.items() if k != "version"} == content:
            continue
        data = {"version": version}
        data.update(content)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            # 굿즈 번역은 수천 줄이라 한 굿즈를 한 줄로 쓴다(용량·비교하기 쉽게)
            if name.startswith("goods_"):
                f.write('{"version": %d, "goods": {\n' % version)
                items = list(content["goods"].items())
                for i, (uid, row) in enumerate(items):
                    f.write(f' "{uid}": {json.dumps(row, ensure_ascii=False)}' + (",\n" if i < len(items) - 1 else "\n"))
                f.write("}}\n")
            else:
                json.dump(data, f, ensure_ascii=False, indent=1)
        changed.append(name)
    return changed


def main():
    version = write_tables()
    print(f"en/ja/zh.json 만듦 (version {version})")
    changed = write_app_files()
    print("앱 번역 파일 " + (", ".join(changed) + " 만듦" if changed else "그대로"))
    if "--report" in sys.argv:
        missing = find_missing()
        print(f"번역 안 된 값 {len(missing)}가지")
        for m in missing:
            print(f"  [{m['section']}] {m['count']:4d}  {m['ko']}")


if __name__ == "__main__":
    main()
