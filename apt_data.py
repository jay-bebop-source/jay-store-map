"""아파트 단지 데이터 수집 (국토교통부 공동주택 API + 네이버 Geocoding).

공공데이터 공동주택 API는 초당 요청 제한이 엄격해서 천천히(약 1건/초) 수집하고,
결과를 data/ 폴더에 파일로 저장해 다시 요청하지 않습니다.

사용법:
    python apt_data.py sigungu            # 시군구 목록 만들기 (전국 단지 목록 1회 수집)
    python apt_data.py build 11350        # 노원구(11350) 단지 수집
    python apt_data.py build 11350 --min 700
    python apt_data.py batch 서울특별시 안양 용인   # 여러 지역 차례로 (기본 0.5초 간격)
"""

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
INFO_DIR = DATA_DIR / "apt_info"
APT_API = "https://apis.data.go.kr/1613000"
GEOCODE_URLS = (
    "https://maps.apigw.ntruss.com/map-geocode/v2/geocode",
    "https://naveropenapi.apigw.ntruss.com/map-geocode/v2/geocode",
)
MIN_INTERVAL = 0.2   # 공동주택 API 호출 시작 간격(초) → 최대 초당 5회
WORKERS = 2          # 동시 요청 수 (초당 10회로 계속 보내면 제공기관 서버가 오류(04)를 냄)
MIN_HOUSEHOLDS = 700


def _env(name: str) -> str:
    # server.py 와 같은 .env 를 사용
    if name not in os.environ:
        env = BASE_DIR / ".env"
        if env.exists():
            for line in env.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return os.environ.get(name, "")


API_ERRORS = {
    "04": "제공기관(국토교통부) 서버 오류(코드 04) — 잠시 후 다시 시도해 주세요",
    "22": "일일 호출 한도 초과(코드 22) — 내일 다시 시도하거나 운영계정을 신청해 주세요",
    "23": "초당 요청 제한 초과(코드 23)",
    "30": "등록되지 않은 서비스키(코드 30) — 활용신청을 확인해 주세요",
}

class FatalApiError(RuntimeError):
    """재시도해도 소용없는 오류 (하루 한도 초과, 키 미등록 등). 수집 전체를 즉시 멈춘다."""


FATAL_CODES = {"22", "30", "31", "32", "33"}
BACKOFF = (5, 15, 30, 60, 120)   # 일시 오류 시 쉬는 시간(초). 합계 약 4분

_rate_lock = threading.Lock()
_last_call = 0.0
_cooldown_until = 0.0            # 오류가 나면 모든 스레드가 이 시각까지 요청을 멈춤
stats = {"calls": 0, "errors": 0}


def _pause_all(seconds: float) -> None:
    global _cooldown_until
    with _rate_lock:
        _cooldown_until = max(_cooldown_until, time.monotonic() + seconds)


def apt_api(path: str, params: dict) -> dict:
    """공동주택 API 호출. response.body 반환.

    - 호출 간격 MIN_INTERVAL 로 전역 속도 제한
    - 04(제공기관 오류)·초당 제한·연결 오류는 모든 요청을 잠시 멈췄다가 점점 길게 쉬며 재시도
    - 22(하루 한도) 등은 FatalApiError 로 즉시 중단
    """
    global _last_call
    key = urllib.parse.unquote(_env("DATA_SERVICE_KEY"))
    url = f"{APT_API}/{path}?" + urllib.parse.urlencode({"serviceKey": key, **params})
    last_err = "알 수 없는 오류"
    for attempt in range(len(BACKOFF) + 1):
        with _rate_lock:
            wait = max(_last_call + MIN_INTERVAL, _cooldown_until) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_call = time.monotonic()
            stats["calls"] += 1
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            if "response" in data:
                code = str((data["response"].get("header") or {}).get("resultCode", "00"))
                if code in ("00", "0"):
                    return data["response"]["body"]
                # 예: resultCode 1 APPLICATION_ERROR — 빈 목록을 정상 결과로 저장하지 않도록 오류 처리
                last_err = f'제공기관 응답 오류: {data["response"]["header"].get("resultMsg")} (코드 {code})'
            else:
                # 오류도 HTTP 200 으로 오는 경우: OpenAPI_ServiceResponse.cmmMsgHeader
                h = data.get("OpenAPI_ServiceResponse", {}).get("cmmMsgHeader", {})
                rc = str(h.get("returnReasonCode"))
                last_err = API_ERRORS.get(rc, f'{h.get("returnAuthMsg")} (코드 {rc})')
                if rc in FATAL_CODES:
                    raise FatalApiError(last_err)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            rc = (re.search(r"returnReasonCode\W+(\d+)", body) or [None, ""])[1]
            last_err = API_ERRORS.get(rc, f"HTTP {e.code}")
            if rc in FATAL_CODES:
                raise FatalApiError(last_err)
            if not (e.code == 429 or e.code >= 500):
                raise RuntimeError(f"공동주택 API HTTP {e.code}: {body[:200]}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            last_err = f"연결 실패 ({type(e).__name__})"
        stats["errors"] += 1
        if attempt < len(BACKOFF):
            _pause_all(BACKOFF[attempt])
    raise RuntimeError(f"공동주택 API 요청 실패: {last_err}")


def _items(body: dict) -> list:
    items = body.get("items") or []
    if isinstance(items, dict):
        items = items.get("item", [])
    return items if isinstance(items, list) else [items]


def _save(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _load(path: Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


# ---------------------------------------------------------------------------
# 시군구 목록
# ---------------------------------------------------------------------------

def build_sigungu_list(log=print) -> list:
    """전국 단지 목록을 받아 시군구 코드/이름/단지 수 목록을 만든다."""
    page, rows, counts, names = 1, 1000, {}, {}
    while True:
        body = apt_api("AptListService4/getTotalAptList4", {"pageNo": page, "numOfRows": rows})
        items = _items(body)
        for a in items:
            code = (a.get("bjdCode") or "")[:5]
            if not code:
                continue
            counts[code] = counts.get(code, 0) + 1
            names[code] = f'{a.get("as1") or ""} {a.get("as2") or ""}'.strip()
        total = int(body.get("totalCount") or 0)
        log(f"전국 단지 목록 {min(page * rows, total)}/{total}")
        if page * rows >= total or not items:
            break
        page += 1
    result = sorted(({"code": c, "name": names[c], "count": n} for c, n in counts.items()), key=lambda x: x["code"])
    _save(DATA_DIR / "sigungu.json", result)
    return result


def sigungu_list() -> list:
    return _load(DATA_DIR / "sigungu.json", [])


# ---------------------------------------------------------------------------
# 단지 정보
# ---------------------------------------------------------------------------

def apt_info(kapt_code: str, with_detail: bool) -> dict:
    """단지 기본(+상세) 정보. 파일 캐시."""
    path = INFO_DIR / f"{kapt_code}.json"
    info = _load(path, {})
    changed = False
    if "basic" not in info:
        info["basic"] = apt_api("AptBasisInfoServiceV6/getAphusBassInfoV6", {"kaptCode": kapt_code}).get("item") or {}
        changed = True
    if with_detail and "detail" not in info:
        info["detail"] = apt_api("AptBasisInfoServiceV6/getAphusDtlInfoV6", {"kaptCode": kapt_code}).get("item") or {}
        changed = True
    if changed:
        _save(path, info)
    return info


def geocode(address: str):
    """네이버 Geocoding: 주소 → (경도, 위도). 키가 없거나 실패하면 None."""
    cid, secret = _env("NAVER_MAP_CLIENT_ID"), _env("NAVER_MAP_CLIENT_SECRET")
    if not (cid and secret and address):
        return None
    for base in GEOCODE_URLS:
        req = urllib.request.Request(
            base + "?" + urllib.parse.urlencode({"query": address}),
            headers={"x-ncp-apigw-api-key-id": cid, "x-ncp-apigw-api-key": secret, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404) and base != GEOCODE_URLS[-1]:
                continue  # 다른 도메인으로 재시도
            raise RuntimeError(f"Geocoding HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}")
        addrs = data.get("addresses") or []
        if addrs:
            return float(addrs[0]["x"]), float(addrs[0]["y"])
        return None
    return None


def address_candidates(basic: dict) -> list:
    """Geocoding 에 차례로 시도할 주소 후보.

    단지 정보의 도로명주소는 '중구 만리동2가 만리재로 175' 처럼 동 이름이 섞여 있어 검색이 안 되는 경우가 있다.
    → 원문, 동 이름을 뺀 도로명주소, 지번주소(kaptAddr, 단지명 제거) 순서로 시도.
    """
    road = (basic.get("doroJuso") or "").strip()
    jibun = (basic.get("kaptAddr") or "").strip()
    name = (basic.get("kaptName") or "").strip()
    cands = [road]
    # '…동1가 ○○로 12' / '…동 ○○길 3' 에서 동·가 토큰 제거
    cands.append(re.sub(r"\s\S+(?:동|가|리)\d*(?:가)?\s(?=\S+(?:로|길)\d*(?:번길)?\s?\d)", " ", road))
    if jibun:
        if name and jibun.endswith(name):
            jibun = jibun[: -len(name)].strip()
        cands.append(jibun)
        cands.append(re.sub(r"\s\S*(?:아파트|단지)\S*$", "", jibun))
    out = []
    for c in cands:
        c = re.sub(r"\s+", " ", c).strip()
        if c and c not in out:
            out.append(c)
    return out


def geocode_apt(basic: dict):
    for addr in address_candidates(basic):
        loc = geocode(addr)
        if loc:
            return loc
    return None


def build_sigungu(code: str, min_households: int = MIN_HOUSEHOLDS, log=print) -> dict:
    """시군구의 대단지 목록을 수집해 data/apts_<code>.json 으로 저장."""
    items, page = [], 1
    while True:
        body = apt_api("AptListService4/getSigunguAptList4", {"sigunguCode": code, "pageNo": page, "numOfRows": 1000})
        got = _items(body)
        items.extend(got)
        if len(items) >= int(body.get("totalCount") or 0) or not got:
            break
        page += 1

    out_path = DATA_DIR / f"apts_{code}.json"
    prev = {a["kaptCode"]: a for a in (_load(out_path, {}) or {}).get("items", [])}
    done = [0]
    done_lock = threading.Lock()
    failed: list = []
    fatal: list = []

    def process(a):
        kc = a["kaptCode"]
        if fatal:                       # 하루 한도 초과 등 → 남은 단지는 요청하지 않음
            failed.append(kc)
            return prev.get(kc)
        try:
            rec = _process(a)
        except FatalApiError as e:
            fatal.append(str(e))
            failed.append(kc)
            rec = prev.get(kc)
        except RuntimeError as e:       # 재시도해도 실패한 단지만 건너뛰고 계속
            failed.append(kc)
            log(f"{code}: {(a.get('kaptName') or kc).strip()} 건너뜀 — {e}")
            rec = prev.get(kc)
        with done_lock:
            done[0] += 1
            if done[0] % 20 == 0 or done[0] == len(items):
                fail = f", 실패 {len(failed)}" if failed else ""
                log(f"{code}: {done[0]}/{len(items)} 단지 확인{fail}")
        return rec

    def _process(a):
        kc = a["kaptCode"]
        info = apt_info(kc, with_detail=False)
        hh = int(float(info["basic"].get("kaptdaCnt") or 0))
        rec = None
        if hh >= min_households:
            info = apt_info(kc, with_detail=True)
            b, d = info["basic"], info.get("detail") or {}
            addr = b.get("doroJuso") or b.get("kaptAddr")
            loc = prev.get(kc, {}).get("loc")
            if not loc:
                try:
                    loc = geocode_apt(b)
                except RuntimeError:
                    loc = None          # 좌표만 없는 채로 저장, 다음 수집 때 다시 시도
            rec = {
                "kaptCode": kc,
                "name": (b.get("kaptName") or a.get("kaptName") or "").strip(),
                "households": hh,
                "dongs": b.get("kaptDongCnt"),
                "useDate": b.get("kaptUsedate"),
                "addr": addr,
                "loc": loc,
                "subwayLine": d.get("subwayLine"),
                "subwayStation": d.get("subwayStation"),
                "subwayTime": d.get("kaptdWtimesub") or "",
                "busTime": d.get("kaptdWtimebus") or "",
                "convenient": d.get("convenientFacility") or "",
                "entranceNum": d.get("entranceNum"),
            }
        return rec

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        apts = [r for r in pool.map(process, items) if r]

    result = {
        "sigungu": code,
        "minHouseholds": min_households,
        "builtAt": time.strftime("%Y-%m-%d %H:%M"),
        "total": len(items),
        "items": apts,
        "failed": failed,            # 다시 수집하면 이 단지들만 새로 요청 (나머지는 캐시)
    }
    _save(out_path, result)
    if fatal:
        raise FatalApiError(f"{fatal[0]} — 확인한 {len(items) - len(failed)}개 단지까지 저장했습니다.")
    return result


def load_sigungu(code: str):
    return _load(DATA_DIR / f"apts_{code}.json")


def run_batch(targets: list, interval: float) -> None:
    """여러 시군구를 차례로 수집. 대상은 5자리 코드 또는 이름 일부(예: 서울특별시, 안양, 용인)."""
    global MIN_INTERVAL
    MIN_INTERVAL = interval
    sg = sigungu_list()
    codes = []
    for t in targets:
        hit = [s["code"] for s in sg if s["code"] == t or (not t.isdigit() and t in s["name"])]
        if not hit:
            print(f"'{t}' 에 해당하는 시군구가 없습니다.")
        codes += [c for c in hit if c not in codes]
    names = {s["code"]: s["name"] for s in sg}
    print(f"수집 대상 {len(codes)}곳: {', '.join(names[c] for c in codes)}", flush=True)

    t0 = time.time()
    for i, code in enumerate(codes, 1):
        head = f"[{i}/{len(codes)}] {names[code]}"
        try:
            r = build_sigungu(code, log=lambda m: None)
            fail = f", 실패 {len(r['failed'])}개" if r["failed"] else ""
            print(f"{head}: 단지 {r['total']}개 중 대단지 {len(r['items'])}개{fail}", flush=True)
        except FatalApiError as e:
            print(f"{head}: 중단 — {e}", flush=True)
            print("하루 한도 초과 등으로 전체 수집을 멈춥니다. 같은 명령을 다시 실행하면 이어서 수집합니다.", flush=True)
            break
        except RuntimeError as e:
            print(f"{head}: 실패 — {e} (다음 지역으로 넘어갑니다)", flush=True)
    mins = (time.time() - t0) / 60
    print(f"전체 종료: {mins:.0f}분, API 호출 {stats['calls']}회, 재시도 {stats['errors']}회", flush=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["batch"] and len(args) >= 2:
        iv = float(args[args.index("--interval") + 1]) if "--interval" in args else 0.5
        targets = [a for i, a in enumerate(args[1:], 1) if a != "--interval" and args[i - 1] != "--interval"]
        run_batch(targets, iv)
    elif args[:1] == ["sigungu"]:
        lst = build_sigungu_list()
        print(f"시군구 {len(lst)}개 저장")
    elif args[:1] == ["build"] and len(args) >= 2:
        mh = int(args[args.index("--min") + 1]) if "--min" in args else MIN_HOUSEHOLDS
        r = build_sigungu(args[1], mh)
        geo = sum(1 for a in r["items"] if a["loc"])
        print(f"완료: 전체 {r['total']}개 중 {mh}세대 이상 {len(r['items'])}개 (좌표 {geo}개)")
    else:
        print(__doc__)
