"""GitHub Pages용 정적 사이트 만들기.

수집해 둔 단지(data/apts_*.json)마다 반경 1km 안 카페와 가장 가까운 상권을 미리 분석해
docs/ 폴더에 화면 파일과 함께 저장한다. 공공데이터 인증키는 docs/에 들어가지 않는다.
(네이버 지도 Client ID는 브라우저에 원래 공개되는 값이라 포함한다.)

사용법:  python export_static.py            # 수집된 전체 지역
         python export_static.py 11350 11680
"""
import json
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import apt_data
import server

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
OUT = DOCS / "data"
MAX_RADIUS = 1000          # 화면 반경 슬라이더 최대값. 카페는 이 반경으로 받아 두고 화면에서 거른다.
KEEP = ("kaptCode", "name", "households", "dongs", "useDate", "addr", "loc",
        "subwayStation", "subwayTime", "busTime")


def analyze(a: dict, rules: list) -> dict:
    out = {k: a.get(k) for k in KEEP}
    if not a.get("loc"):
        out["error"] = "좌표 없음"
        return out
    lng, lat = a["loc"]
    r = server.cafes_near(lng, lat, MAX_RADIUS)
    if "error" in r:
        raise RuntimeError(f"{a['name']}: 카페 조회 실패 ({r['error']})")
    cafes = []
    for c in r["cafes"]:
        group, brand = server.classify_cafe(c["name"], rules)
        cafes.append({"name": c["name"], "branch": c["branch"], "distance": c["distance"],
                      "group": group, "brand": brand})
    gap, zname = server.point_zone_gap(lng, lat)
    out.update(cafes=cafes, zoneGapM=gap, nearestZone=zname)
    return out


def export_region(code: str, rules: list) -> dict:
    data = apt_data.load_sigungu(code)
    with ThreadPoolExecutor(max_workers=6) as pool:
        items = list(pool.map(lambda a: analyze(a, rules), data["items"]))
    payload = {"sigungu": code, "minHouseholds": data["minHouseholds"], "builtAt": data["builtAt"],
               "analyzedAt": time.strftime("%Y-%m-%d %H:%M"), "maxRadius": MAX_RADIUS, "items": items}
    (OUT / f"apts_{code}.json").write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                                           encoding="utf-8")
    return payload


def main(codes: list) -> None:
    names = {s["code"]: s["name"] for s in apt_data.sigungu_list()}
    available = sorted(p.stem.split("_")[1] for p in apt_data.DATA_DIR.glob("apts_*.json"))
    codes = codes or available
    OUT.mkdir(parents=True, exist_ok=True)

    # 화면 파일 복사 (public/ → docs/)
    for f in server.PUBLIC_DIR.iterdir():
        if f.is_file():
            shutil.copy2(f, DOCS / f.name)
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")
    (OUT / "config.json").write_text(json.dumps({
        "static": True,
        "naverClientId": server.NAVER_MAP_CLIENT_ID,
        "naverKeyParam": server.NAVER_MAP_KEY_PARAM,
    }), encoding="utf-8")

    rules = server.load_competitors()
    t0 = time.time()
    for i, code in enumerate(codes, 1):
        t = time.time()
        p = export_region(code, rules)
        ok = [a for a in p["items"] if not a.get("error")]
        print(f"[{i}/{len(codes)}] {names.get(code, code)}: 단지 {len(ok)}개, {time.time() - t:.0f}초", flush=True)

    # 지역 목록 + 지도 중심 → 지역 찾기에 쓸 단지 좌표
    regions = []
    for p in sorted(OUT.glob("apts_*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        pts = [a["loc"] for a in d["items"] if a.get("loc")]
        regions.append({"code": d["sigungu"], "name": names.get(d["sigungu"], d["sigungu"]),
                        "count": len(d["items"]), "analyzedAt": d["analyzedAt"],
                        "points": [[round(x, 5), round(y, 5)] for x, y in pts]})
    (OUT / "sigungu.json").write_text(json.dumps(regions, ensure_ascii=False, separators=(",", ":")),
                                      encoding="utf-8")
    print(f"완료: {len(regions)}개 지역, {time.time() - t0:.0f}초")


if __name__ == "__main__":
    main(sys.argv[1:])
