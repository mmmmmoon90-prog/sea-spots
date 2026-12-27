"""
추출된 장소를 카카오로 위치 확인 → 같은 장소끼리 합치기 → 근처 화장실·바다낚시지수 붙이기 → 지도와 엑셀 생성.

- 같은 카카오 장소(또는 200m 안의 같은 이름)는 한 곳으로 합침. '영상 수'는 그 장소를 다룬 영상 개수.
- 근처 공중화장실: 카카오에서 반경 700m 안 '화장실' 검색 (data/toilet_cache.json에 저장해 재사용)
- 바다낚시지수: 15km 안의 가장 가까운 지수 지점을 연결 (data/fishing_index.json, 매일 갱신)
결과: site/index.html (지도), output/바다낚시_차박_장소.xlsx, output/not_found.csv

환경변수: KAKAO_REST_API_KEY(필수)
"""
import csv
import glob
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict

import requests
from rapidfuzz import fuzz

KEY = os.environ.get("KAKAO_REST_API_KEY", "")
KAKAO = os.environ.get("KAKAO_API_BASE", "https://dapi.kakao.com") + "/v2/local/search/keyword.json"
DATA = os.environ.get("DATA_DIR", "data")
OUT = os.environ.get("OUTPUT_DIR", "output")
SITE = os.environ.get("SITE_DIR", "site")
HERE = os.path.dirname(os.path.abspath(__file__))
GEO_CACHE = os.path.join(DATA, "geocode_cache.json")
TOILET_CACHE = os.path.join(DATA, "toilet_cache.json")
INDEX_FILE = os.path.join(DATA, "fishing_index.json")
# 바다와 닿지 않는 시·군(강·호수 낚시터에는 바다낚시지수를 붙이지 않는다)
INLAND_SIDO = {"서울", "대전", "세종", "광주", "대구", "충북"}
INLAND_SIGUNGU = {
    "강원": "춘천 원주 홍천 횡성 영월 평창 정선 철원 화천 양구 인제 태백",
    "경기": "여주 이천 양평 가평 포천 연천 동두천 양주 의정부 남양주 구리 하남 광주 용인 안성 성남 수원 오산 의왕 군포 과천 안양 광명 부천 고양 파주",
    "충남": "천안 공주 논산 계룡 금산 부여 청양 예산",
    "전북": "전주 익산 정읍 남원 완주 진안 무주 장수 임실 순창",
    "전남": "나주 담양 곡성 구례 화순 장성",
    "경북": "안동 구미 김천 영주 영천 상주 문경 경산 의성 청송 영양 청도 고령 성주 칠곡 예천 봉화 군위",
    "경남": "밀양 양산 의령 함안 창녕 산청 함양 거창 합천 진주",
}


def is_inland(region):
    parts = (region or "").split()
    if not parts:
        return False
    if parts[0] in INLAND_SIDO:
        return True
    sgg = parts[1].rstrip("시군구") if len(parts) > 1 else ""
    return sgg in INLAND_SIGUNGU.get(parts[0], "").split()


TERRAIN_TAGS = ("테트라포드", "석축", "갯바위", "난간 있음", "데크·잔교", "발판 편함", "테트라포드 없음",
                "밑걸림 많음", "밑걸림 적음", "추락·미끄럼 주의", "밀물 고립 주의")


def spot_terrain(p, fixed):
    """낚시 자리 정보. data/terrain.json(사람이 읽고 분류한 값)이 있으면 그것을, 없으면 영상 추출값을 쓴다."""
    if not p["fishing"]:
        return None
    f = fixed.get(p["key"])
    if f:
        return {"t": [t for t in f.get("tags") or [] if t in TERRAIN_TAGS], "q": f.get("quote") or "",
                "b": f.get("beginner") or False}
    tr = p.get("terr")
    if not tr or not (tr["tags"] or tr["note"]):
        return None
    return {"t": [t for t in TERRAIN_TAGS if tr["tags"].get(t)], "q": tr["note"],
            "b": tr["yes"] > 0 and tr["no"] == 0}


_LV = {"매우좋음": 5, "좋음": 4, "보통": 3, "나쁨": 2, "매우나쁨": 1}


def index_days(rows):
    """날짜별·오전/오후별로 한 줄씩 요약한다(상세 화면용)."""
    out = []
    for date in sorted({r.get("date") for r in rows if r.get("date")}):
        parts = []
        for noon in ("오전", "오후", "일"):
            rs = [r for r in rows if r.get("date") == date and (r.get("noon") or "일") == noon]
            if not rs:
                continue
            best = max(rs, key=lambda r: _LV.get(r.get("index"), 0))
            fish = [r.get("fish") for r in rs if r.get("fish") and r.get("fish") not in ("-", "기타어종")]
            good = [r.get("fish") for r in rs if _LV.get(r.get("index"), 0) >= 4
                    and r.get("fish") and r.get("fish") not in ("-", "기타어종")]
            wv = [v for r in rs for v in (r.get("wave_min"), r.get("wave_max")) if isinstance(v, (int, float))]
            tp = [v for r in rs for v in (r.get("temp_min"), r.get("temp_max")) if isinstance(v, (int, float))]
            parts.append({"n": noon, "i": best.get("index"), "t": best.get("tide") or "",
                          "w": [min(wv), max(wv)] if wv else None, "c": max(tp) if tp else None,
                          "g": list(dict.fromkeys(good)), "all": bool(fish) and len(set(good)) == len(set(fish))})
        if parts:
            out.append({"d": date, "p": parts})
    return out


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def km(a_lat, a_lon, b_lat, b_lon):
    r = 6371.0
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def kakao(params):
    for attempt in range(5):
        r = requests.get(KAKAO, params=params, headers={"Authorization": f"KakaoAK {KEY}"}, timeout=20)
        if r.status_code == 200:
            return r.json().get("documents", [])
        if r.status_code in (401, 403):
            sys.exit(f"카카오 API 키 오류({r.status_code}): {r.text[:200]}")
        time.sleep(2 ** attempt)
    return []


def simplify(s):
    return re.sub(r"[\s()\[\]·.,'\"-]", "", s or "").lower()


def region_tokens(region):
    toks = []
    for t in (region or "").split():
        toks.append(t[:-1] if len(t) > 2 and t[-1] in "시군구도" else t)
    return [t for t in toks if t]


REGION_FIX = [(r"^전남광주통합특별시", "전남"), (r"^(강원|전북|제주)특별자치도", r"\1"),
              (r"^(서울|부산|대구|인천|광주|대전|울산)(특별시|광역시)", r"\1"), (r"^세종특별자치시", "세종"),
              (r"^경상남도", "경남"), (r"^경상북도", "경북"), (r"^전라남도", "전남"), (r"^전라북도", "전북"),
              (r"^충청남도", "충남"), (r"^충청북도", "충북"), (r"^경기도", "경기")]


def norm_region(addr):
    r = " ".join((addr or "").split()[:2])
    for pat, rep in REGION_FIX:
        r = re.sub(pat, rep, r)
    return r


# 낚시·차박 장소가 될 수 없는 카카오 장소(시청·역·식당·편의점·주유소·가게 등)는 위치 후보에서 뺌
BAD_GROUP = {"FD6", "CE7", "CS2", "MT1", "AC5", "AG2", "BK9", "HP8", "PM9", "OL7", "SC4", "PS3", "SW8", "PO3"}
BAD_TOP = ("음식점", "쇼핑", "서비스,산업", "가정,생활", "의료,건강", "교육,학문", "금융,보험", "부동산", "자동차", "사회,공공기관")
BAD_NAME = r"(시청|군청|구청|도청|청사|주민센터|행정복지센터|읍사무소|면사무소|역|터미널|주유소|충전소|편의점|민박|모텔|호텔|펜션|식당|횟집|카페|마트|시장|빵집)$"
# '명품 노지', '숨은 차박지'처럼 장소 이름이 아닌 일반 표현 (이것만으로는 위치를 찾지 않음)
GENERIC = re.compile(r"^(명품|숨은|숨겨진|비밀|최고의?|무료|조용한|나만의|인생|오션뷰|바다뷰|뷰맛집|역대급|1만원|만원)?"
                     r"(노지|노지캠핑지?|차박지?|차박명소|캠핑지|포인트|낚시터|명당|스팟|해변|바다|바닷가|방파제|갯바위|항구|섬|강변|계곡|주차장)?$")


def is_generic(name):
    return bool(GENERIC.match(simplify(name)))


def bad_place(doc, query):
    cat = doc.get("category_name") or ""
    if doc.get("category_group_code") in BAD_GROUP or cat.startswith(BAD_TOP):
        return True
    if "숙박" in cat and not re.search(r"(캠핑|야영|글램핑|오토캠)", cat + doc.get("place_name", "")):
        return True
    m = re.search(BAD_NAME, simplify(doc.get("place_name")))
    return bool(m) and m.group(1) not in simplify(query)  # 찾던 이름에 '역'·'시장'이 들어 있으면 허용


PLACE_END = r"(항|포구|방파제|방조제|해수욕장|해변|선착장|등대|쉼터|저수지|갯바위|해안|공원|캠핑장|오토캠핑장|휴게소|센터)"


def base_names(name):
    """'사천진항 1번 작은방파제' → ['사천진항'], '33센터 (새만금방조제 F포인트)' → ['33센터', '새만금방조제'] 처럼
    세부 포인트 이름에서 지도에서 찾을 수 있는 상위 장소 이름 후보를 뽑음."""
    out = []
    inner = re.findall(r"\(([^)]*)\)", name)
    main = re.sub(r"\([^)]*\)", " ", name).split()
    for k in range(len(main) - 1, 0, -1):
        out.append(" ".join(main[:k]))
    for part in [" ".join(main)] + inner:
        m = re.match(r"^(.+?" + PLACE_END + r")", part.replace(" ", ""))
        if m:
            out.append(m.group(1))
    seen, res = {name}, []
    for c in out:
        c = c.strip()
        if len(c) >= 2 and c not in seen and not is_generic(c) and not re.search(r"(포인트|구간|구역|근처|번)$", c):
            seen.add(c)
            res.append(c)
    return res[:4]


def geocode(name, region, cache):
    key = f"{region}|{name}"
    if key in cache:
        return cache[key]
    toks = region_tokens(region)
    n = simplify(name)
    # '태안', '거제시'처럼 지역 이름뿐이면 시청 같은 엉뚱한 곳이 잡히므로 찾지 않음
    if is_generic(name) or n in [simplify(t) for t in toks] or re.fullmatch(r".{1,4}(시|군|구|읍|면)", n):
        cache[key] = None
        return None
    best = None
    for q in ([f"{region} {name}".strip(), name] if region else [name]):
        docs = kakao({"query": q, "size": 15})
        for d in docs:
            if bad_place(d, name):
                continue
            addr = (d.get("address_name") or "") + " " + (d.get("road_address_name") or "")
            if toks and not any(t in addr for t in toks[-1:] + toks[:1]):
                continue  # 지역이 전혀 안 맞으면 버림 (동명이인 장소 방지)
            a, b = simplify(name), simplify(d["place_name"])
            score = fuzz.ratio(a, b)
            if len(b) <= len(a) * 1.6 + 2:  # '신시도항' ↔ '…숲속의집 신시도항'처럼 엉뚱한 긴 이름은 부분일치 인정 안 함
                score = max(score, fuzz.partial_ratio(a, b) - 5)
            if best is None or score > best[0]:
                best = (score, d)
        if best and best[0] >= 75:
            break
    doc = best[1] if best and best[0] >= 70 else None
    cache[key] = None if doc is None else {
        "place_name": doc["place_name"], "lat": float(doc["y"]), "lon": float(doc["x"]),
        "address": doc.get("road_address_name") or doc.get("address_name", ""),
        "addr_region": norm_region(doc.get("address_name")),
        "category": (doc.get("category_name") or "").split(" > ")[-1],
        "cat_full": doc.get("category_name") or "",
        "url": doc.get("place_url", ""),
    }
    return cache[key]


def toilets_near(lat, lon, cache):
    key = f"{lat:.4f},{lon:.4f}"
    if key not in cache:
        docs = kakao({"query": "화장실", "x": lon, "y": lat, "radius": 700, "sort": "distance", "size": 5})
        cache[key] = [{"name": d["place_name"], "m": int(d.get("distance") or 0)}
                      for d in docs if "화장실" in d["place_name"]]
    return cache[key]


def main():
    if not KEY:
        sys.exit("KAKAO_REST_API_KEY 환경변수가 없습니다.")
    os.makedirs(OUT, exist_ok=True)
    os.makedirs(SITE, exist_ok=True)
    geo, tcache = load_json(GEO_CACHE, {}), load_json(TOILET_CACHE, {})
    if geo.get("__v") != 2:  # 예전 규칙으로 찾은 결과는 새 규칙(시청·가게·일반 표현 제외)으로 한 번 다시 찾기
        geo = {"__v": 2}

    mentions = []
    for path in glob.glob(os.path.join(DATA, "extracted", "*.json")):
        rec = load_json(path, {})
        for s in rec.get("spots") or []:
            if (s.get("name") or "").strip():
                mentions.append((rec["video"], s))
    print(f"장소 언급 {len(mentions)}건")

    # 1차: 이름 그대로 → 안 되면 상위 장소 이름(사천진항 1번 방파제 → 사천진항)으로 위치 확인
    located = []  # (video, s, g, point여부)
    for i, (video, s) in enumerate(mentions, 1):
        name, region = s["name"].strip(), (s.get("region") or "").strip()
        g, is_point = geocode(name, region, geo), False
        if not g:
            for b in base_names(name):
                g = geocode(b, region, geo)
                if g:
                    is_point = True
                    break
        located.append((video, s, g, is_point))
        if i % 200 == 0:
            save_json(GEO_CACHE, geo)
            print(f"  위치 확인 {i}/{len(mentions)}", flush=True)

    # 2차: 지도에 이름 자체가 없는 곳('A포인트 4-90번 구역' 등)은 같은 영상에서 찾은 대표 장소(항구 우선)에 붙임
    by_video = defaultdict(list)
    for video, s, g, is_point in located:
        if g:
            by_video[video["video_id"]].append((s, g))
    resolved, missing = [], []
    for video, s, g, is_point in located:
        if not g:
            name = s["name"].strip()
            cands = by_video.get(video["video_id"], [])
            same = [c for c in cands if not s.get("region") or (c[0].get("region") or "") == s.get("region")]
            # '태안 숨겨진 노지', '명품 노지 (위치 미기재)'처럼 어딘지 특정되지 않는 이름은 아무 데나 붙이지 않음
            core = re.sub(r"\([^)]*\)", " ", name)
            for t in region_tokens(s.get("region")):
                core = core.replace(t, " ")
            if is_generic(core) or re.search(r"(미상|미확인|미기재|명칭 ?없)", name):
                missing.append((video, s))
                continue
            hit = next((c for c in same if simplify(c[1]["place_name"]) in simplify(name)
                        or simplify(c[0]["name"]) in simplify(name)), None)  # '너울쉼터 근처' → 너울쉼터
            subpoint = re.search(r"(포인트|구역|구간|번|근처|인근|주변|앞|옆|뒤|아래|밑|초입|끝|외항|내항|방파제|갯바위|선착장|등대|테트라|삼발이|석축|좌대|해변|노지|차박지|주차장)", name)
            if not hit and subpoint:
                ports = [c for c in same if re.search(r"(항|포구|방조제|방파제|선착장)$", c[1]["place_name"])]
                pool = ports or same
                if pool:
                    top = Counter(c[1]["place_name"] for c in pool).most_common(1)[0][0]
                    hit = next(c for c in pool if c[1]["place_name"] == top)
            if not hit:
                missing.append((video, s))
                continue
            g, is_point = hit[1], True
        resolved.append((video, s, g, is_point))

    places = {}
    for video, s, g, is_point in resolved:
        name = s["name"].strip()
        point = None
        if is_point:
            bits = []
            if s.get("species"):
                bits.append("어종 " + ", ".join(s["species"][:5]))
            bits += (s.get("tips") or [])[:2]
            bits += ["주의: " + w for w in (s.get("warnings") or [])[:1]]
            if s.get("chabak") and not s.get("fishing"):
                bits.insert(0, "차박")
            point = {"n": name, "d": " · ".join(bits)[:160]}
        pid = re.search(r"(\d+)\s*$", g["url"] or "")
        key = "k" + pid.group(1) if pid else f"p{round(g['lat'], 4)}_{round(g['lon'], 4)}"
        p = places.setdefault(key, {
            "key": key, "name": g["place_name"], "lat": g["lat"], "lon": g["lon"], "address": g["address"],
            "region": g["addr_region"], "kakao": g["url"], "kinds": Counter(), "fishing": 0, "chabak": 0,
            "species": Counter(), "fac": defaultdict(lambda: [0, 0]), "view": Counter(), "tips": [],
            "warnings": [], "reviews": [], "videos": {}, "aliases": set(), "points": []})
        p["region"] = norm_region(g["addr_region"])
        if point:
            old = next((x for x in p["points"] if x["n"] == point["n"]), None)
            if not old:
                p["points"].append(point)
            elif not old["d"]:
                old["d"] = point["d"]
        else:
            p["aliases"].add(name)
        p["videos"][video["video_id"]] = {"title": video["title"], "channel": video["channel"]}
        if s.get("kind"):
            p["kinds"][s["kind"]] += 1
        p["fishing"] += 1 if s.get("fishing") else 0
        p["chabak"] += 1 if s.get("chabak") else 0
        p["species"].update(x.strip() for x in s.get("species") or [] if x.strip())
        for k, v in (s.get("facilities") or {}).items():
            if v is True:
                p["fac"][k][0] += 1
            elif v is False:
                p["fac"][k][1] += 1
        p["view"].update(x.strip() for x in s.get("view") or [] if x.strip())
        p["tips"] += [t for t in s.get("tips") or [] if t not in p["tips"]]
        p["warnings"] += [t for t in s.get("warnings") or [] if t not in p["warnings"]]
        p["reviews"] += s.get("reviews") or []
        tr = p.setdefault("terr", {"tags": Counter(), "yes": 0, "no": 0, "note": ""})
        tr["tags"].update(x for x in s.get("terrain") or [] if x in TERRAIN_TAGS)
        if s.get("beginner") is True:
            tr["yes"] += 1
        elif s.get("beginner") is False:
            tr["no"] += 1
        if s.get("terrain_note") and not tr["note"]:
            tr["note"] = str(s["terrain_note"]).strip()[:120]
    save_json(GEO_CACHE, geo)
    terrain_fixed = load_json(os.path.join(DATA, "terrain.json"), {})

    # 바다낚시지수 지점
    idx = load_json(INDEX_FILE, {})
    stations = idx.get("stations") or []

    spots = []
    for n, p in enumerate(places.values(), 1):
        fac = {k: ("yes" if y > no else "no" if no > y else None) for k, (y, no) in p["fac"].items()}
        toilets = toilets_near(p["lat"], p["lon"], tcache)
        if n % 200 == 0:
            save_json(TOILET_CACHE, tcache)
        if toilets and fac.get("toilet") is None:
            fac["toilet"] = "near"
        near = None
        if p["fishing"] and stations and not is_inland(p["region"]) \
                and not (p["kinds"] and p["kinds"].most_common(1)[0][0] == "강변"):
            cand = [(km(p["lat"], p["lon"], st["lat"], st["lon"]), st) for st in stations]
            if cand:
                d, st = min(cand, key=lambda c: c[0])
                near = {"name": st["name"], "type": st["type"], "km": round(d, 1), "days": index_days(st["rows"])}
        revs = sorted(p["reviews"], key=lambda r: -(r.get("likes") or 0))
        spots.append({
            "key": p["key"], "name": p["name"], "lat": p["lat"], "lon": p["lon"], "address": p["address"],
            "region": p["region"], "kakao": p["kakao"],
            "kind": p["kinds"].most_common(1)[0][0] if p["kinds"] else "",
            "fishing": p["fishing"] > 0, "chabak": p["chabak"] > 0, "videos_n": len(p["videos"]),
            "species": [s for s, _ in p["species"].most_common(12)],
            "fac": fac, "toilets": toilets[:3], "view": [v for v, _ in p["view"].most_common(4)],
            "tips": p["tips"][:6], "warnings": p["warnings"][:6],
            "good": sum(1 for r in p["reviews"] if r.get("verdict") == "good"),
            "bad": sum(1 for r in p["reviews"] if r.get("verdict") == "bad"),
            "reviews": [{"t": r["text"], "v": r.get("verdict"), "l": r.get("likes", 0)} for r in revs[:4]],
            "videos": [{"id": k, **v} for k, v in list(p["videos"].items())[:5]],
            "aliases": ", ".join(sorted(a for a in p["aliases"] if a != p["name"]))[:100],
            "points": p["points"][:12],
            "index": near,
            "terrain": spot_terrain(p, terrain_fixed),
        })
    save_json(TOILET_CACHE, tcache)
    spots.sort(key=lambda s: (-s["videos_n"], -s["good"]))

    meta = {"built_at": time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 9 * 3600)),
            "index_at": idx.get("fetched_at")}
    try:
        import extras
        meta["featured"] = extras.apply_featured(spots, DATA)
        meta["choh"] = extras.load_choh(DATA)
        meta["season"] = extras.load_season(DATA)
    except Exception as e:
        print("이번 주 추천·조황 붙이기 실패:", e)
    with open(os.path.join(HERE, "map_template.html"), encoding="utf-8") as f:
        html = f.read().replace("/*__SPOTS__*/[]", json.dumps([{k: v for k, v in s.items() if k not in ("videos", "reviews")} for s in spots], ensure_ascii=False)) \
                       .replace("/*__META__*/{}", json.dumps(meta, ensure_ascii=False))
    with open(os.path.join(SITE, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)

    write_excel(spots, missing)
    print(f"장소 {len(spots)}곳 (낚시 {sum(s['fishing'] for s in spots)}, 차박 {sum(s['chabak'] for s in spots)}), "
          f"위치 못 찾음 {len(missing)}건 → site/index.html, output/")


def write_excel(spots, missing):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    yn = {"yes": "O", "no": "X", "near": "근처", None: ""}
    wb = Workbook()
    ws = wb.active
    ws.title = "장소"
    head = ["지역", "장소", "종류", "낚시", "차박", "다룬 영상 수", "세부 포인트", "어종", "화장실", "수세식", "개수대",
            "무료", "취사", "근처 화장실", "뷰", "팁", "주의", "좋았다 후기", "별로 후기", "주소", "카카오맵"]
    ws.append(head)
    for s in sorted(spots, key=lambda s: (s["region"], -s["videos_n"])):
        f = s["fac"]
        ws.append([s["region"], s["name"], s["kind"], "O" if s["fishing"] else "", "O" if s["chabak"] else "",
                   s["videos_n"], " / ".join(p["n"] + (f" ({p['d']})" if p["d"] else "") for p in s["points"]), ", ".join(s["species"]), yn[f.get("toilet")], yn[f.get("flush_toilet")],
                   yn[f.get("water")], yn[f.get("free")], yn[f.get("cooking_ok")],
                   ", ".join(f'{t["name"]}({t["m"]}m)' for t in s["toilets"]), ", ".join(s["view"]),
                   " / ".join(s["tips"]), " / ".join(s["warnings"]), s["good"], s["bad"], s["address"], s["kakao"]])
    ws2 = wb.create_sheet("위치 못 찾음")
    ws2.append(["지역", "장소", "영상", "채널"])
    for v, s in missing:
        ws2.append([s.get("region", ""), s["name"], v["title"], v["channel"]])
    for sheet in wb.worksheets:
        for c in sheet[1]:
            c.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        for col in sheet.columns:
            w = max(len(str(c.value or "")) for c in col[:200])
            sheet.column_dimensions[col[0].column_letter].width = min(max(6, w * 1.2), 45)
    wb.save(os.path.join(OUT, "바다낚시_차박_장소.xlsx"))


if __name__ == "__main__":
    main()
