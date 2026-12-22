"""상가 지도 백엔드 서버 (Python 표준 라이브러리만 사용).

- public/ 폴더의 정적 파일을 제공합니다.
- /api/config  : 프론트엔드에 네이버 지도 Client ID 전달
- /api/stores  : 공공데이터(소상공인 상가정보) 사각형 영역 조회를 대신 호출 (인증키 숨김)
- /api/categories : 업종 대분류 목록
"""

import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import apt_data

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_API_BASE = "https://apis.data.go.kr/B553077/api/open/sdsc2"


def load_env(path: Path) -> None:
    """간단한 .env 파서: KEY=VALUE 형식, # 주석 허용."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")

NAVER_MAP_CLIENT_ID = os.environ.get("NAVER_MAP_CLIENT_ID", "")
NAVER_MAP_KEY_PARAM = os.environ.get("NAVER_MAP_KEY_PARAM", "ncpKeyId")
DATA_SERVICE_KEY = os.environ.get("DATA_SERVICE_KEY", "")
PORT = int(os.environ.get("PORT", "8000"))
PAGE_SIZE = 1000  # 공공데이터 API 1회 최대 조회 건수
MAX_PAGES = 5     # 한 번에 최대 5,000건까지 조회


DATA_RATE = 8                    # 상가정보 API 초당 최대 호출 수
_data_rate_lock = threading.Lock()
_data_last_call = 0.0
_data_cooldown = [0.0]           # 429 를 받으면 이 시각까지 모든 호출 대기


def call_data_api(operation: str, params: dict) -> dict:
    """공공데이터 API 호출. 실패 시 {'error': ...} 반환."""
    if not DATA_SERVICE_KEY:
        return {"error": ".env 파일에 DATA_SERVICE_KEY가 없습니다."}

    # 서비스키는 '디코딩' 키를 넣으면 urlencode가 알맞게 인코딩합니다.
    # '인코딩' 키(%가 포함된 키)를 넣은 경우 이중 인코딩을 막기 위해 먼저 디코딩합니다.
    key = urllib.parse.unquote(DATA_SERVICE_KEY)
    query = urllib.parse.urlencode({"serviceKey": key, "type": "json", **params})
    url = f"{DATA_API_BASE}/{operation}?{query}"

    global _data_last_call
    raw = None
    err = "알 수 없는 오류"
    for attempt, backoff in enumerate((1, 2, 4, 8, 15, None)):
        # 전역 속도 제한: 동시에 여러 분석이 돌아도 초당 DATA_RATE 회 이하로
        with _data_rate_lock:
            wait = max(_data_last_call + 1 / DATA_RATE, _data_cooldown[0]) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _data_last_call = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
            break
        except urllib.error.HTTPError as e:
            err = f"공공데이터 API HTTP 오류 {e.code}"
            if not (e.code == 429 or e.code >= 500):
                return {"error": err}
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = f"공공데이터 API 연결 실패: {getattr(e, 'reason', e)}"
        if backoff is None:
            return {"error": err}
        # 429 등: 모든 요청을 잠시 멈췄다가 재시도
        with _data_rate_lock:
            _data_cooldown[0] = max(_data_cooldown[0], time.monotonic() + backoff)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # 키 오류 등은 XML로 응답이 오는 경우가 있습니다.
        return {"error": "공공데이터 API 응답을 해석할 수 없습니다.", "raw": raw[:500]}

    header = data.get("header", {})
    code = str(header.get("resultCode", ""))
    if code == "03":  # NODATA_ERROR: 결과 없음
        return {"items": [], "totalCount": 0}
    if code not in ("00", ""):
        return {"error": f"공공데이터 API 오류 {code}: {header.get('resultMsg', '')}"}

    body = data.get("body", {}) or {}
    items = body.get("items", []) or []
    if isinstance(items, dict):  # 일부 응답은 {"item": [...]} 형태
        items = items.get("item", [])
    if isinstance(items, dict):
        items = [items]
    return {"items": items, "totalCount": body.get("totalCount", len(items))}


STORE_FIELDS = (
    "bizesId", "bizesNm", "brchNm",
    "indsLclsCd", "indsLclsNm", "indsMclsNm", "indsSclsNm",
    "rdnmAdr", "lnoAdr", "bldNm", "flrNo", "lon", "lat",
)


# ---------------------------------------------------------------------------
# 상권(항아리 상권 분석)
# ---------------------------------------------------------------------------

# 생활밀착 업종으로 보는 대분류: 음식, 소매, 수리·개인, 교육, 보건의료
LIVING_CODES = {"I2", "G2", "S2", "P1", "Q1"}
ZONE_TILE_W, ZONE_TILE_H = 0.08, 0.04   # 상권 사각형 조회 1회 허용 크기 이내
NEIGHBOR_PAD = 0.012                    # 이웃 상권 탐색용 여백 (약 1km)
GAP_CAP_M = 1000                        # 고립도 거리 상한 (NEIGHBOR_PAD 이내여야 함)

_zone_cache: dict = {}      # trarNo -> 상권 정보(경계 포함)
_tile_cache: dict = {}      # 타일 키 -> trarNo 목록
_metric_cache: dict = {}    # trarNo -> 업종 구성
_cache_lock = threading.Lock()


def parse_wkt(wkt: str) -> list:
    """POLYGON / MULTIPOLYGON WKT 에서 외곽 링 목록 [[[lng, lat], ...], ...] 추출."""
    rings = []
    for part in re.findall(r"\(\(([^()]+)\)", wkt or ""):
        ring = []
        for pair in part.split(","):
            xy = pair.split()
            if len(xy) >= 2:
                ring.append([float(xy[0]), float(xy[1])])
        if ring:
            rings.append(ring)
    return rings


def _tile_zones(tx: int, ty: int) -> list:
    """타일 하나(격자 좌표)의 상권 번호 목록. 결과는 캐시."""
    key = (tx, ty)
    with _cache_lock:
        if key in _tile_cache:
            return _tile_cache[key]
    minx, miny = tx * ZONE_TILE_W, ty * ZONE_TILE_H
    r = call_data_api("storeZoneInRectangle", {
        "minx": minx, "miny": miny, "maxx": minx + ZONE_TILE_W, "maxy": miny + ZONE_TILE_H,
        "numOfRows": 1000,
    })
    if "error" in r:
        raise RuntimeError(r["error"])
    ids = []
    with _cache_lock:
        for z in r["items"]:
            no = str(z.get("trarNo"))
            ids.append(no)
            if no not in _zone_cache:
                rings = parse_wkt(z.get("coords", ""))
                pts = [p for ring in rings for p in ring]
                if not pts:
                    continue
                _zone_cache[no] = {
                    "trarNo": no,
                    "name": z.get("mainTrarNm"),
                    "sido": z.get("ctprvnNm"),
                    "sigungu": z.get("signguNm"),
                    "area": z.get("trarArea"),
                    "stdrDt": z.get("stdrDt"),
                    "rings": rings,
                    "bbox": (min(p[0] for p in pts), min(p[1] for p in pts),
                             max(p[0] for p in pts), max(p[1] for p in pts)),
                }
        _tile_cache[key] = ids
    return ids


def zones_in_bbox(minx, miny, maxx, maxy) -> list:
    tiles = [(tx, ty)
             for tx in range(math.floor(minx / ZONE_TILE_W), math.floor(maxx / ZONE_TILE_W) + 1)
             for ty in range(math.floor(miny / ZONE_TILE_H), math.floor(maxy / ZONE_TILE_H) + 1)]
    if len(tiles) > 12:
        raise ValueError("영역이 너무 넓습니다. 지도를 더 확대해 주세요.")
    with ThreadPoolExecutor(max_workers=6) as pool:
        id_lists = list(pool.map(lambda t: _tile_zones(*t), tiles))
    seen = dict.fromkeys(i for ids in id_lists for i in ids)
    return [_zone_cache[i] for i in seen if i in _zone_cache]


def _sample(points: list, n: int = 120) -> list:
    step = max(1, len(points) // n)
    return points[::step]


def _bbox_intersects(a, b) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def nearest_gap_m(zone: dict, others: list) -> tuple:
    """다른 상권 경계까지의 최단 거리(m, 경계 점 기준 근사)와 그 상권 이름."""
    pts = _sample([p for ring in zone["rings"] for p in ring])
    lat0 = math.radians((zone["bbox"][1] + zone["bbox"][3]) / 2)
    kx, ky = 111320 * math.cos(lat0), 110540   # 1도당 미터
    pad_deg = GAP_CAP_M / ky
    zb = zone["bbox"]
    search = (zb[0] - pad_deg / math.cos(lat0), zb[1] - pad_deg, zb[2] + pad_deg / math.cos(lat0), zb[3] + pad_deg)

    best, best_name = GAP_CAP_M, None
    for o in others:
        if o["trarNo"] == zone["trarNo"] or not _bbox_intersects(search, o["bbox"]):
            continue
        for qx, qy in _sample([p for ring in o["rings"] for p in ring]):
            for px, py in pts:
                d = math.hypot((px - qx) * kx, (py - qy) * ky)
                if d < best:
                    best, best_name = d, o["name"]
    return round(best), best_name


def zone_mix(trar_no: str) -> dict:
    """상권 내 상가 업종 구성 (첫 1,000건 기준). 결과는 캐시."""
    with _cache_lock:
        if trar_no in _metric_cache:
            return _metric_cache[trar_no]
    r = call_data_api("storeListInArea", {"key": trar_no, "numOfRows": 1000, "pageNo": 1})
    if "error" in r:
        return {"error": r["error"]}
    counts: dict = {}
    names: dict = {}
    for s in r["items"]:
        c = s.get("indsLclsCd")
        counts[c] = counts.get(c, 0) + 1
        names[c] = s.get("indsLclsNm")
    sampled = sum(counts.values())
    living = sum(v for k, v in counts.items() if k in LIVING_CODES)
    mix = {
        "storeCount": int(r["totalCount"] or 0),
        "livingRatio": round(living / sampled, 3) if sampled else None,
        "categories": sorted(
            ({"code": k, "name": names[k], "count": v} for k, v in counts.items()),
            key=lambda x: -x["count"],
        ),
    }
    with _cache_lock:
        _metric_cache[trar_no] = mix
    return mix


def analyze_zones(minx, miny, maxx, maxy) -> list:
    view = (minx, miny, maxx, maxy)
    candidates = zones_in_bbox(minx - NEIGHBOR_PAD, miny - NEIGHBOR_PAD,
                               maxx + NEIGHBOR_PAD, maxy + NEIGHBOR_PAD)
    visible = [z for z in candidates if _bbox_intersects(view, z["bbox"])]
    if len(visible) > 150:
        raise ValueError("상권이 너무 많습니다. 지도를 더 확대해 주세요.")
    with ThreadPoolExecutor(max_workers=8) as pool:
        mixes = list(pool.map(lambda z: zone_mix(z["trarNo"]), visible))
    out = []
    for z, mix in zip(visible, mixes):
        # 여백(NEIGHBOR_PAD) 안의 이웃은 항상 포함되므로 결과를 캐시해도 같음
        if "gap" not in z:
            z["gap"] = nearest_gap_m(z, candidates)
        gap, near = z["gap"]
        out.append({
            "trarNo": z["trarNo"], "name": z["name"], "sido": z["sido"], "sigungu": z["sigungu"],
            "area": z["area"], "stdrDt": z["stdrDt"], "rings": z["rings"],
            "gapM": gap, "nearestName": near, **mix,
        })
    return out


# ---------------------------------------------------------------------------
# 경쟁 카페 판별
# ---------------------------------------------------------------------------

CAFE_SCLS_CD = "I21201"  # 상가정보 소분류: 카페
COMPETITORS_FILE = BASE_DIR / "competitors.json"


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def load_competitors() -> list:
    """competitors.json → [(그룹, 브랜드, [키워드...]), ...]. 매 요청마다 읽어 수정 즉시 반영."""
    data = json.loads(COMPETITORS_FILE.read_text(encoding="utf-8"))
    rules = []
    for group, brands in data.items():
        if group.startswith("_"):
            continue
        for brand, keywords in brands.items():
            rules.append((group, brand, [_norm(k) for k in keywords]))
    return rules


def classify_cafe(name: str, rules: list):
    n = _norm(name)
    for group, brand, keywords in rules:
        if any(k in n for k in keywords):
            return group, brand
    return None, None


def cafes_near(lng: float, lat: float, radius: int) -> dict:
    """반경 내 카페 목록과 경쟁 카페 판별 결과."""
    r = call_data_api("storeListInRadius", {
        "radius": radius, "cx": lng, "cy": lat,
        "indsSclsCd": CAFE_SCLS_CD, "numOfRows": 1000,
    })
    if "error" in r:
        return r
    rules = load_competitors()
    kx = 111320 * math.cos(math.radians(lat))
    cafes = []
    for s in r["items"]:
        group, brand = classify_cafe(s.get("bizesNm"), rules)
        try:
            dist = round(math.hypot((float(s["lon"]) - lng) * kx, (float(s["lat"]) - lat) * 110540))
        except (KeyError, TypeError, ValueError):
            dist = None
        cafes.append({
            "name": s.get("bizesNm"), "branch": s.get("brchNm"),
            "addr": s.get("rdnmAdr") or s.get("lnoAdr"), "lon": s.get("lon"), "lat": s.get("lat"),
            "distance": dist, "group": group, "brand": brand,
        })
    cafes.sort(key=lambda c: (c["group"] is None, c["distance"] if c["distance"] is not None else 1e9))
    competitors = [c for c in cafes if c["group"]]
    return {"cafes": cafes, "competitorCount": len(competitors), "cafeCount": len(cafes)}


# ---------------------------------------------------------------------------
# 아파트 대단지 분석 (무인카페 후보)
# ---------------------------------------------------------------------------

_cafe_cache: dict = {}          # (kaptCode, radius) -> cafes_near 결과
_zone_gap_cache: dict = {}      # kaptCode -> (거리m, 상권명)
_build_jobs: dict = {}          # 시군구 코드 -> {"status", "message"}
_locate_cache: dict = {}        # (경도, 위도 반올림) -> {"code", "name"}


def _point_in_ring(x, y, ring) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def point_zone_gap(lng: float, lat: float) -> tuple:
    """단지 중심에서 가장 가까운 상권 경계까지 거리(m). 상권 안이면 0."""
    pad = 0.008
    zones = zones_in_bbox(lng - pad, lat - pad, lng + pad, lat + pad)
    kx, ky = 111320 * math.cos(math.radians(lat)), 110540
    best, name = GAP_CAP_M, None
    for z in zones:
        if any(_point_in_ring(lng, lat, ring) for ring in z["rings"]):
            return 0, z["name"]
        for px, py in _sample([p for ring in z["rings"] for p in ring], 200):
            d = math.hypot((px - lng) * kx, (py - lat) * ky)
            if d < best:
                best, name = d, z["name"]
    return round(best), name


def _analyze_apt(a: dict, radius: int) -> dict:
    out = {k: v for k, v in a.items()}
    if not a.get("loc"):
        out["error"] = "좌표 없음"
        return out
    lng, lat = a["loc"]
    key = (a["kaptCode"], radius)
    if key not in _cafe_cache:
        r = cafes_near(lng, lat, radius)
        if "error" in r:
            out["error"] = r["error"]
            return out
        _cafe_cache[key] = r
    cafes = _cafe_cache[key]
    if a["kaptCode"] not in _zone_gap_cache:
        try:
            _zone_gap_cache[a["kaptCode"]] = point_zone_gap(lng, lat)
        except (RuntimeError, ValueError) as e:
            out["error"] = str(e)
            return out
    gap, zname = _zone_gap_cache[a["kaptCode"]]
    # 경쟁 판별은 매번 다시 (competitors.json 수정 즉시 반영)
    rules = load_competitors()
    cafe_list = []
    for c in cafes["cafes"]:
        g, b = classify_cafe(c["name"], rules)
        cafe_list.append({**c, "group": g, "brand": b})
    out.update({
        "cafes": cafe_list,
        "competitorCount": sum(1 for c in cafe_list if c["group"]),
        "zoneGapM": gap,
        "nearestZone": zname,
    })
    return out


def analyze_apts(code: str, radius: int):
    data = apt_data.load_sigungu(code)
    if data is None:
        return None
    with ThreadPoolExecutor(max_workers=6) as pool:
        items = list(pool.map(lambda a: _analyze_apt(a, radius), data["items"]))
    return {**data, "items": items, "radius": radius}


def start_build(code: str) -> dict:
    job = _build_jobs.get(code)
    if job and job["status"] == "running":
        return job
    job = {"status": "running", "message": "수집 시작…"}
    _build_jobs[code] = job

    def run():
        try:
            r = apt_data.build_sigungu(code, log=lambda m: job.update(message=m))
            job.update(message=f"대단지 {len(r['items'])}개 · 주변 카페와 상권 분석 중…")
            analyze_apts(code, 300)   # 기본 반경으로 미리 분석해 첫 화면을 빠르게
            job.update(status="done", message=f"완료: 대단지 {len(r['items'])}개")
        except Exception as e:  # 수집 실패 내용을 화면에 그대로 보여줌
            job.update(status="error", message=str(e))

    threading.Thread(target=run, daemon=True).start()
    return job


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC_DIR), **kwargs)

    def send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        if parsed.path == "/api/config":
            return self.send_json({
                "naverClientId": NAVER_MAP_CLIENT_ID,
                "naverKeyParam": NAVER_MAP_KEY_PARAM,
            })

        if parsed.path == "/api/categories":
            result = call_data_api("largeUpjongList", {})
            if "error" in result:
                return self.send_json(result, 502)
            cats = [{"code": i.get("indsLclsCd"), "name": i.get("indsLclsNm")} for i in result["items"]]
            return self.send_json({"items": cats})

        if parsed.path == "/api/stores":
            try:
                minx, miny, maxx, maxy = (float(qs[k]) for k in ("minx", "miny", "maxx", "maxy"))
            except (KeyError, ValueError):
                return self.send_json({"error": "minx, miny, maxx, maxy 파라미터가 필요합니다."}, 400)

            params = {"minx": minx, "miny": miny, "maxx": maxx, "maxy": maxy, "numOfRows": PAGE_SIZE}
            if qs.get("indsLclsCd"):
                params["indsLclsCd"] = qs["indsLclsCd"]

            # 첫 페이지로 전체 개수를 확인한 뒤, 나머지 페이지를 동시에 조회 (최대 MAX_PAGES)
            first = call_data_api("storeListInRectangle", {**params, "pageNo": 1})
            if "error" in first:
                return self.send_json(first, 502)
            total = int(first["totalCount"] or 0)
            pages = min(MAX_PAGES, -(-total // PAGE_SIZE))
            items = list(first["items"])
            if pages > 1:
                with ThreadPoolExecutor(max_workers=pages - 1) as pool:
                    results = pool.map(
                        lambda n: call_data_api("storeListInRectangle", {**params, "pageNo": n}),
                        range(2, pages + 1),
                    )
                    for r in results:
                        items.extend(r.get("items", []))

            stores = [{k: s.get(k) for k in STORE_FIELDS} for s in items]
            return self.send_json({"items": stores, "totalCount": total})

        if parsed.path == "/api/sigungu":
            return self.send_json({"items": apt_data.sigungu_list()})

        if parsed.path == "/api/locate":
            # 좌표가 속한 시군구: 근처 상가 1건의 시군구 코드를 사용 (약 100m 격자로 캐시)
            try:
                lng, lat = float(qs["cx"]), float(qs["cy"])
            except (KeyError, ValueError):
                return self.send_json({"error": "cx, cy 파라미터가 필요합니다."}, 400)
            key = (round(lng, 3), round(lat, 3))
            if key not in _locate_cache:
                found = None
                for radius in (300, 1000, 2000):
                    r = call_data_api("storeListInRadius", {"radius": radius, "cx": lng, "cy": lat, "numOfRows": 1})
                    if "error" in r:
                        return self.send_json(r, 502)
                    if r["items"]:
                        it = r["items"][0]
                        found = {"code": it.get("signguCd"), "name": f'{it.get("ctprvnNm", "")} {it.get("signguNm", "")}'.strip()}
                        break
                _locate_cache[key] = found
            return self.send_json(_locate_cache[key] or {"code": None})

        if parsed.path == "/api/apts":
            code = qs.get("sigungu", "")
            if not re.fullmatch(r"\d{5}", code):
                return self.send_json({"error": "sigungu(5자리 시군구 코드)가 필요합니다."}, 400)
            radius = max(100, min(int(qs.get("radius", 300) or 300), 1000))
            result = analyze_apts(code, radius)
            if result is None:
                job = _build_jobs.get(code)
                return self.send_json({"notBuilt": True, "job": job})
            return self.send_json(result)

        if parsed.path == "/api/apts/build":
            code = qs.get("sigungu", "")
            if not re.fullmatch(r"\d{5}", code):
                return self.send_json({"error": "sigungu(5자리 시군구 코드)가 필요합니다."}, 400)
            if qs.get("start") == "1":
                return self.send_json(start_build(code))
            return self.send_json(_build_jobs.get(code) or {"status": "none"})

        if parsed.path == "/api/cafes":
            try:
                lng, lat = float(qs["cx"]), float(qs["cy"])
                radius = max(50, min(int(qs.get("radius", 300)), 2000))
            except (KeyError, ValueError):
                return self.send_json({"error": "cx, cy 파라미터가 필요합니다."}, 400)
            result = cafes_near(lng, lat, radius)
            return self.send_json(result, 502 if "error" in result else 200)

        if parsed.path == "/api/zones":
            try:
                minx, miny, maxx, maxy = (float(qs[k]) for k in ("minx", "miny", "maxx", "maxy"))
            except (KeyError, ValueError):
                return self.send_json({"error": "minx, miny, maxx, maxy 파라미터가 필요합니다."}, 400)
            try:
                return self.send_json({"items": analyze_zones(minx, miny, maxx, maxy)})
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
            except RuntimeError as e:
                return self.send_json({"error": str(e)}, 502)

        return super().do_GET()

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


def main():
    if not NAVER_MAP_CLIENT_ID:
        print("경고: .env 에 NAVER_MAP_CLIENT_ID 가 없습니다.")
    if not DATA_SERVICE_KEY:
        print("경고: .env 에 DATA_SERVICE_KEY 가 없습니다.")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"서버 실행 중: http://localhost:{PORT}  (종료: Ctrl+C)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
