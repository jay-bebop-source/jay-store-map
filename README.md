# 상가 지도 (store-map)

네이버 지도 API와 공공데이터포털의 **소상공인시장진흥공단 상가(상권)정보** API를 사용해 지도에 상가 위치를 표시하는 웹입니다.

## 준비
1. `.env.example`을 복사해 `.env`로 저장하고 키를 입력합니다.
   - `NAVER_MAP_CLIENT_ID`: 네이버 클라우드 플랫폼 Maps Application의 Client ID
     (Web 서비스 URL에 `http://localhost`, `http://127.0.0.1` 등록 필요)
   - `DATA_SERVICE_KEY`: 공공데이터포털 인증키
2. Python 3.10 이상이 필요합니다. 추가 패키지는 없습니다.

## 실행
```
python server.py
```
브라우저에서 http://localhost:8000 을 엽니다.

## 기능
- 지도를 움직이면 현재 화면 영역의 상가를 조회해 마커로 표시합니다. (줌 17 이상, 한 번에 최대 5,000개)
- 업종 대분류 필터, 상호명 검색
- 마커 또는 목록을 클릭하면 상호, 업종, 주소를 보여줍니다.

## 구조
- `server.py`: 정적 파일 제공 + 공공데이터 API 프록시 (인증키를 브라우저에 노출하지 않음)
- `public/`: 지도 화면 (HTML/CSS/JS)

## GitHub Pages (정적 사이트)
서버 없이 **무인카페 단지** 모드만 보여주는 버전입니다. 수집해 둔 단지마다 반경 1km 안 카페와 가까운 상권을 미리 분석해 `docs/`에 저장합니다. 공공데이터 인증키는 들어가지 않습니다.

```
python apt_data.py batch 서울특별시 안양 용인   # 단지 데이터 수집 (data/, git 제외)
python export_static.py                        # docs/ 갱신 (약 5분)
git add docs && git commit -m "Update static data" && git push
```
- GitHub 저장소 Settings → Pages → Branch `main`, 폴더 `/docs`
- 네이버 클라우드 Maps Application의 Web 서비스 URL에 `https://jay-bebop-source.github.io` 추가
- 카페 정보는 `export_static.py`를 실행한 시점 기준입니다. 주기적으로 다시 실행해 주세요.
