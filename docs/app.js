// 상가 지도 프론트엔드
const STORE_MIN_ZOOM = 17;   // 상가: 이 줌 이상에서 조회 (넓은 영역은 데이터가 너무 많음)
const ZONE_MIN_ZOOM = 15;    // 상권: 이 줌 이상에서 조회 (공공데이터 API 영역 제한)
const DEFAULT_CENTER = [37.5665, 126.9780]; // 서울시청

// 항아리 점수 정규화 기준
const GAP_MIN_M = 30, GAP_MAX_M = 500;        // 30m 이하 0점 ~ 500m 이상 만점
const LIVING_MIN = 0.5, LIVING_MAX = 0.95;    // 50% 이하 0점 ~ 95% 이상 만점

const COLORS = ['#e74c3c', '#3498db', '#2ecc71', '#f39c12', '#9b59b6', '#1abc9c',
                '#e67e22', '#34495e', '#e84393', '#00b894', '#6c5ce7', '#fdcb6e'];

const $ = id => document.getElementById(id);
const $status = $('status'), $list = $('list'), $category = $('category'), $keyword = $('keyword');
const $wIso = $('w-iso'), $wLiving = $('w-living');

let map, infoWindow;
let mode = 'stores';
let STATIC = false;        // GitHub Pages 정적 사이트: 서버 없이 docs/data/*.json 을 읽음
let regions = [];          // 정적 모드: 지역 목록 (지역 찾기용 단지 좌표 포함)
const rawApts = {};        // 정적 모드: 지역 코드 -> 파일 내용
let markers = [], polygons = [];
let stores = [], zones = [];
let requestSeq = 0;
const colorByCode = {};

// ---------- 공통 ----------
function setStatus(text, isError = false) {
  $status.textContent = text;
  $status.classList.toggle('error', isError);
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function colorFor(code) {
  if (!colorByCode[code]) {
    colorByCode[code] = COLORS[Object.keys(colorByCode).length % COLORS.length];
  }
  return colorByCode[code];
}

function clamp01(x) { return Math.max(0, Math.min(1, x)); }

function debounce(fn, ms) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

function loadNaverScript(clientId, keyParam) {
  return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = `https://oapi.map.naver.com/openapi/v3/maps.js?${keyParam}=${encodeURIComponent(clientId)}`;
    s.onload = resolve;
    s.onerror = () => reject(new Error('네이버 지도 스크립트를 불러오지 못했습니다.'));
    document.head.appendChild(s);
  });
}

function clearMap() {
  markers.forEach(m => m.setMap(null));
  polygons.forEach(p => p.setMap(null));
  markers = [];
  polygons = [];
  infoWindow.close();
  $list.innerHTML = '';
}

function refresh() {
  if (mode === 'stores') return loadStores();
  if (mode === 'zones') return loadZones();
  if (mode === 'apts' && $('auto-region').checked) return locateRegion();
}

// ---------- 상가 모드 ----------
async function loadCategories() {
  try {
    const res = await fetch('/api/categories');
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '업종 목록 조회 실패');
    for (const c of data.items) {
      colorFor(c.code);
      const opt = document.createElement('option');
      opt.value = c.code;
      opt.textContent = c.name;
      $category.appendChild(opt);
    }
  } catch (e) {
    console.warn(e);
  }
}

function storeInfoHtml(s) {
  const name = s.brchNm ? `${s.bizesNm} ${s.brchNm}` : s.bizesNm;
  const floor = s.flrNo ? ` ${s.flrNo}층` : '';
  return `<div class="info">
    <div class="name">${escapeHtml(name)}</div>
    <div class="cat">${escapeHtml([s.indsLclsNm, s.indsMclsNm, s.indsSclsNm].filter(Boolean).join(' > '))}</div>
    <div class="addr">${escapeHtml(s.rdnmAdr || s.lnoAdr)}${escapeHtml(floor)}</div>
    ${s.bldNm ? `<div class="addr">${escapeHtml(s.bldNm)}</div>` : ''}
  </div>`;
}

function renderStores() {
  clearMap();
  const kw = $keyword.value.trim().toLowerCase();
  const visible = kw ? stores.filter(s => (s.bizesNm || '').toLowerCase().includes(kw)) : stores;

  const frag = document.createDocumentFragment();
  for (const s of visible) {
    const lat = parseFloat(s.lat), lng = parseFloat(s.lon);
    if (!isFinite(lat) || !isFinite(lng)) continue;

    const marker = new naver.maps.Marker({
      position: new naver.maps.LatLng(lat, lng),
      map,
      title: s.bizesNm,
      icon: {
        content: `<div class="marker" style="background:${colorFor(s.indsLclsCd)}"></div>`,
        anchor: new naver.maps.Point(9, 9),
      },
    });
    const open = () => {
      infoWindow.setContent(storeInfoHtml(s));
      infoWindow.open(map, marker);
    };
    naver.maps.Event.addListener(marker, 'click', open);
    markers.push(marker);

    const li = document.createElement('li');
    li.innerHTML = `<div class="name">${escapeHtml(s.bizesNm)}${s.brchNm ? ' ' + escapeHtml(s.brchNm) : ''}</div>
      <div class="meta">${escapeHtml(s.indsSclsNm || s.indsMclsNm || '')} · ${escapeHtml(s.rdnmAdr || s.lnoAdr || '')}</div>`;
    li.addEventListener('click', () => { map.panTo(marker.getPosition()); open(); });
    frag.appendChild(li);
  }
  $list.appendChild(frag);
  return visible.length;
}

async function loadStores() {
  if (map.getZoom() < STORE_MIN_ZOOM) {
    stores = [];
    renderStores();
    setStatus(`지도를 더 확대하면 상가가 표시됩니다. (현재 줌 ${map.getZoom()}, 필요 ${STORE_MIN_ZOOM} 이상)`);
    return;
  }

  const b = map.getBounds();
  const params = new URLSearchParams({
    minx: b.getMin().x, miny: b.getMin().y,
    maxx: b.getMax().x, maxy: b.getMax().y,
  });
  if ($category.value) params.set('indsLclsCd', $category.value);

  const seq = ++requestSeq;
  setStatus('상가 정보를 불러오는 중…');
  try {
    const res = await fetch('/api/stores?' + params);
    const data = await res.json();
    if (seq !== requestSeq || mode !== 'stores') return; // 더 최신 요청이 있으면 무시
    if (!res.ok) throw new Error(data.error || '상가 조회 실패');

    stores = data.items;
    const shown = renderStores();
    const more = data.totalCount > stores.length ? ` (전체 ${data.totalCount}개 중 ${stores.length}개만 조회됨 — 더 확대해 주세요)` : '';
    setStatus(`상가 ${shown}개 표시${more}`);
  } catch (e) {
    if (seq !== requestSeq) return;
    setStatus(e.message, true);
  }
}

// ---------- 항아리 상권 모드 ----------
function zoneScore(z) {
  const wIso = Number($wIso.value) / 100;
  const wLiving = 1 - wIso;
  const iso = clamp01((z.gapM - GAP_MIN_M) / (GAP_MAX_M - GAP_MIN_M));
  const living = z.livingRatio == null ? 0 : clamp01((z.livingRatio - LIVING_MIN) / (LIVING_MAX - LIVING_MIN));
  return { total: Math.round((wIso * iso + wLiving * living) * 100), iso, living };
}

// 점수(0~100) → 색 (연노랑 → 주황 → 빨강)
function scoreColor(score) {
  const stops = [[255, 243, 176], [243, 156, 18], [192, 57, 43]];
  const t = score / 100 * (stops.length - 1);
  const i = Math.min(Math.floor(t), stops.length - 2), f = t - i;
  const c = stops[i].map((v, k) => Math.round(v + (stops[i + 1][k] - v) * f));
  return `rgb(${c.join(',')})`;
}

function zoneInfoHtml(z, sc) {
  const cats = (z.categories || []).slice(0, 6)
    .map(c => `<tr><td>${escapeHtml(c.name)}</td><td>${c.count}개</td></tr>`).join('');
  const living = z.livingRatio == null ? '-' : `${Math.round(z.livingRatio * 100)}%`;
  const gap = z.gapM >= 1000 ? '1km 이상' : `${z.gapM}m`;
  return `<div class="info">
    <div class="name">${escapeHtml(z.name)}</div>
    <div class="addr">${escapeHtml(z.sido)} ${escapeHtml(z.sigungu)} · 면적 ${Number(z.area || 0).toLocaleString()}㎡</div>
    <div>항아리 점수 <span class="score">${sc.total}점</span></div>
    <table>
      <tr><td>고립도</td><td>${Math.round(sc.iso * 100)}점</td><td>가장 가까운 상권 ${gap}${z.nearestName ? ` (${escapeHtml(z.nearestName)})` : ''}</td></tr>
      <tr><td>생활밀착</td><td>${Math.round(sc.living * 100)}점</td><td>생활밀착 업종 ${living}</td></tr>
    </table>
    <div class="addr" style="margin-top:6px">상가 ${Number(z.storeCount || 0).toLocaleString()}개 · 업종 구성</div>
    <table>${cats}</table>
  </div>`;
}

function zoneCenter(z) {
  const pts = z.rings.flat();
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  return new naver.maps.LatLng((Math.min(...ys) + Math.max(...ys)) / 2, (Math.min(...xs) + Math.max(...xs)) / 2);
}

function renderZones() {
  clearMap();
  const scored = zones.map(z => ({ z, sc: zoneScore(z) })).sort((a, b) => b.sc.total - a.sc.total);

  const frag = document.createDocumentFragment();
  for (const { z, sc } of scored) {
    const color = scoreColor(sc.total);
    const open = () => {
      infoWindow.setContent(zoneInfoHtml(z, sc));
      infoWindow.open(map, zoneCenter(z));
    };
    for (const ring of z.rings) {
      const poly = new naver.maps.Polygon({
        map,
        paths: [ring.map(([x, y]) => new naver.maps.LatLng(y, x))],
        fillColor: color,
        fillOpacity: 0.25 + 0.45 * sc.total / 100,
        strokeColor: color,
        strokeWeight: 2,
        clickable: true,
      });
      naver.maps.Event.addListener(poly, 'click', open);
      polygons.push(poly);
    }

    const li = document.createElement('li');
    li.innerHTML = `<span class="score">${sc.total}점</span>
      <div class="name">${escapeHtml(z.name)}</div>
      <div class="meta">상가 ${Number(z.storeCount || 0).toLocaleString()}개 · 생활밀착 ${z.livingRatio == null ? '-' : Math.round(z.livingRatio * 100) + '%'} · 이웃 상권 ${z.gapM >= 1000 ? '1km+' : z.gapM + 'm'}</div>`;
    li.addEventListener('click', () => { map.panTo(zoneCenter(z)); open(); });
    frag.appendChild(li);
  }
  $list.appendChild(frag);
}

async function loadZones() {
  if (map.getZoom() < ZONE_MIN_ZOOM) {
    zones = [];
    renderZones();
    setStatus(`지도를 더 확대하면 상권이 표시됩니다. (현재 줌 ${map.getZoom()}, 필요 ${ZONE_MIN_ZOOM} 이상)`);
    return;
  }

  const b = map.getBounds();
  const params = new URLSearchParams({
    minx: b.getMin().x, miny: b.getMin().y,
    maxx: b.getMax().x, maxy: b.getMax().y,
  });

  const seq = ++requestSeq;
  setStatus('상권을 분석하는 중… (처음 보는 지역은 몇 초 걸립니다)');
  try {
    const res = await fetch('/api/zones?' + params);
    const data = await res.json();
    if (seq !== requestSeq || mode !== 'zones') return;
    if (!res.ok) throw new Error(data.error || '상권 조회 실패');

    zones = data.items;
    renderZones();
    setStatus(zones.length ? `상권 ${zones.length}개 · 점수 높은 순` : '이 영역에는 상권이 없습니다.');
  } catch (e) {
    if (seq !== requestSeq) return;
    setStatus(e.message, true);
  }
}

// ---------- 무인카페 단지 모드 ----------
let apts = null;          // /api/apts 결과
let radiusCircle = null;
let buildTimer = null;
let aptSeq = 0;

// "5~10분이내", "20분초과" 같은 문자열 → 0~1 (멀수록 1). 정보 없으면 null
function subwayFactor(s) {
  if (!s) return null;
  if (/초과/.test(s)) return 1;
  const nums = (s.match(/\d+/g) || []).map(Number);
  if (!nums.length) return null;
  return clamp01((Math.max(...nums) - 5) / 15);   // 5분이내 0 · 10분 0.33 · 15분 0.67 · 20분 1
}

function aptScore(a) {
  const w = { sub: +$('w-sub').value, zone: +$('w-zone').value, hh: +$('w-hh').value };
  const sumW = w.sub + w.zone + w.hh || 1;
  const sub = subwayFactor(a.subwayTime);
  const f = {
    sub: sub ?? 0.5,                                  // 정보 없음은 중간값
    zone: clamp01((a.zoneGapM ?? 0) / 500),           // 상권 안 0 · 500m 이상 1
    hh: clamp01((a.households - 700) / 1300),         // 700세대 0 · 2000세대 이상 1
  };
  const total = Math.round((w.sub * f.sub + w.zone * f.zone + w.hh * f.hh) / sumW * 100);
  return { total, f, subKnown: sub !== null };
}

// 주소에서 시·군·구만 뽑기: "경기도 수원시 장안구 …" → "수원시 장안구"
function areaOf(addr) {
  const parts = String(addr || '').split(/\s+/).slice(1);
  const out = [];
  for (const t of parts) {
    if (!/(시|군|구)$/.test(t)) break;
    out.push(t);
  }
  return out.join(' ');
}

// 네이버 지도 검색 링크 (API 호출 없음). 상호가 없으면 null
function naverSearchUrl(c, area) {
  const q = [c.name, c.branch, areaOf(c.addr) || area].filter(Boolean).join(' ').trim();
  return c.name ? `https://map.naver.com/p/search/${encodeURIComponent(q)}` : null;
}

// 네이버 지도는 다른 페이지 안(iframe)에 띄울 수 없어서, 화면 오른쪽 절반에 별도 창으로 연다.
// 같은 창 이름을 써서 다른 카페를 누르면 그 창의 내용만 바뀐다.
function openNaverWindow(url) {
  const sw = screen.availWidth, sh = screen.availHeight;
  const w = Math.round(sw * 0.45), left = (screen.availLeft || 0) + sw - w, top = screen.availTop || 0;
  const win = window.open(url, 'naverMap', `popup=yes,width=${w},height=${sh},left=${left},top=${top}`);
  if (!win) return false;          // 팝업 차단 시 기본 동작(새 탭)으로
  win.focus();
  return true;
}

document.addEventListener('click', e => {
  const a = e.target.closest && e.target.closest('a.naver-link');
  if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;  // Ctrl+클릭 등은 새 탭
  if (openNaverWindow(a.href)) e.preventDefault();
});

function aptInfoHtml(a, sc) {
  const comps = a.cafes.filter(c => c.group);
  const others = a.cafes.filter(c => !c.group);
  const area = areaOf(a.addr);
  const row = c => {
    const label = `${escapeHtml(c.name)}${c.branch ? ' ' + escapeHtml(c.branch) : ''}`;
    const url = naverSearchUrl(c, area);
    const name = url ? `<a class="naver-link" href="${url}" target="_blank" rel="noopener" title="네이버 지도에서 보기 (화면 오른쪽 창)">${label}</a>` : `${label} <span class="addr">(링크 없음)</span>`;
    return `<tr><td>${name}</td><td>${c.distance ?? '-'}m</td>${c.brand ? `<td class="comp">${escapeHtml(c.brand)}</td>` : ''}</tr>`;
  };
  return `<div class="info" style="max-width:320px">
    <div class="name">${escapeHtml(a.name)}</div>
    <div class="addr">${escapeHtml(a.addr)}</div>
    <div>${a.households.toLocaleString()}세대 · ${escapeHtml(a.dongs ?? '-')}개 동${a.useDate ? ` · ${escapeHtml(String(a.useDate).slice(0, 4))}년 입주` : ''}</div>
    <div style="margin-top:4px">점수 <span class="score">${a.competitorCount ? '제외' : sc.total + '점'}</span></div>
    <table>
      <tr><td>지하철</td><td>${Math.round(sc.f.sub * 100)}점</td><td>${a.subwayStation ? escapeHtml(a.subwayStation) + ' ' : ''}${escapeHtml(a.subwayTime || '정보 없음')}</td></tr>
      <tr><td>상권 거리</td><td>${Math.round(sc.f.zone * 100)}점</td><td>${a.zoneGapM === 0 ? '상권 안' : (a.zoneGapM >= 1000 ? '1km 이상' : a.zoneGapM + 'm')}${a.nearestZone ? ` (${escapeHtml(a.nearestZone)})` : ''}</td></tr>
      <tr><td>세대수</td><td>${Math.round(sc.f.hh * 100)}점</td><td>${a.households.toLocaleString()}세대</td></tr>
      ${a.busTime ? `<tr><td>버스</td><td></td><td>${escapeHtml(a.busTime)}</td></tr>` : ''}
    </table>
    <div class="addr" style="margin-top:6px">반경 ${apts.radius}m 카페 ${a.cafes.length}개
      ${comps.length ? `· <span class="comp">경쟁 ${comps.length}개</span>` : '· 경쟁 없음'}</div>
    <div class="cafes"><table>${comps.map(row).join('')}${others.map(row).join('')}</table></div>
    ${others.length ? '<div class="addr">※ 상호에 "무인"이 없는 무인카페는 직접 확인이 필요합니다.</div>' : ''}
  </div>`;
}

function renderApts() {
  clearMap();
  if (radiusCircle) { radiusCircle.setMap(null); radiusCircle = null; }
  if (!apts) return;
  const showEx = $('show-excluded').checked;
  const list = apts.items
    .filter(a => !a.error)
    .map(a => ({ a, sc: aptScore(a) }))
    .filter(({ a }) => showEx || !a.competitorCount)
    .sort((x, y) => (!!x.a.competitorCount - !!y.a.competitorCount) || y.sc.total - x.sc.total);

  const frag = document.createDocumentFragment();
  for (const { a, sc } of list) {
    const ex = a.competitorCount > 0;
    const size = Math.round(18 + 14 * clamp01((a.households - 700) / 2300));
    const pos = new naver.maps.LatLng(a.loc[1], a.loc[0]);
    const marker = new naver.maps.Marker({
      position: pos, map, title: a.name, zIndex: ex ? 1 : 100 + sc.total,
      icon: {
        content: `<div class="apt-marker${ex ? ' excluded' : ''}" style="width:${size}px;height:${size}px;background:${scoreColor(sc.total)}">${ex ? '×' : sc.total}</div>`,
        anchor: new naver.maps.Point(size / 2 + 2, size / 2 + 2),
      },
    });
    const open = () => {
      infoWindow.setContent(aptInfoHtml(a, sc));
      infoWindow.open(map, marker);
      if (radiusCircle) radiusCircle.setMap(null);
      radiusCircle = new naver.maps.Circle({
        map, center: pos, radius: apts.radius,
        strokeColor: '#2c6ecb', strokeOpacity: .8, strokeWeight: 1, fillColor: '#2c6ecb', fillOpacity: .06,
      });
    };
    naver.maps.Event.addListener(marker, 'click', open);
    markers.push(marker);

    const li = document.createElement('li');
    if (ex) li.classList.add('excluded');
    li.innerHTML = `<span class="score">${ex ? '제외' : sc.total + '점'}</span>
      <div class="name">${escapeHtml(a.name)}</div>
      <div class="meta">${a.households.toLocaleString()}세대 · 지하철 ${escapeHtml(a.subwayTime || '정보 없음')}
        ${ex ? `<span class="tag bad">경쟁 ${a.competitorCount}</span>` : ''}
        ${a.cafes.length - a.competitorCount ? `<span class="tag">기타 카페 ${a.cafes.length - a.competitorCount}</span>` : ''}</div>`;
    li.addEventListener('click', () => { map.panTo(pos); open(); });
    frag.appendChild(li);
  }
  $list.appendChild(frag);

  const ok = apts.items.filter(a => !a.error);
  const excluded = ok.filter(a => a.competitorCount).length;
  const noLoc = apts.items.filter(a => a.error === '좌표 없음').length;
  const otherErr = apts.items.filter(a => a.error && a.error !== '좌표 없음');
  let msg = `${apts.minHouseholds}세대 이상 ${apts.items.length}개 중 후보 ${ok.length - excluded}개 · 경쟁 카페로 제외 ${excluded}개`;
  if (noLoc) msg += ` · 좌표 없음 ${noLoc}개`;
  if (STATIC && apts.analyzedAt) msg += ` · 카페 기준 ${apts.analyzedAt.slice(0, 10)}`;
  if (otherErr.length) msg += ` · 분석 실패 ${otherErr.length}개 (${otherErr[0].error})`;
  setStatus(msg, ok.length === 0);
}

async function loadSigunguList() {
  let data;
  if (STATIC) {
    regions = await (await fetch('data/sigungu.json')).json();
    data = { items: regions };
  } else {
    data = await (await fetch('/api/sigungu')).json();
  }
  const $s = $('sigungu');
  $s.innerHTML = '<option value="">지역을 선택하세요</option>';
  for (const s of data.items) {
    const opt = document.createElement('option');
    opt.value = s.code;
    opt.textContent = `${s.name} (${s.count})`;
    $s.appendChild(opt);
  }
  if (!data.items.length) {
    $s.innerHTML = '<option value="11350">서울특별시 노원구</option>';
  }
  const saved = localStorage.getItem('sigungu');
  if (saved && [...$s.options].some(o => o.value === saved)) $s.value = saved;
}

let locateSeq = 0;

// 지도 중심이 속한 시군구로 자동 전환
async function locateRegion() {
  const c = map.getCenter();
  const seq = ++locateSeq;
  try {
    const r = STATIC ? locateStatic(c.x, c.y) : await (await fetch(`/api/locate?cx=${c.x}&cy=${c.y}`)).json();
    if (seq !== locateSeq || mode !== 'apts' || !$('auto-region').checked) return;
    if (!r.code) return setStatus(STATIC ? '이 근처는 아직 데이터가 없습니다. (서울, 안양, 용인 등 수집한 지역만 볼 수 있습니다)' : '지도 중심의 지역을 찾지 못했습니다.');
    const $s = $('sigungu');
    if (![...$s.options].some(o => o.value === r.code)) {
      apts = null; renderApts();
      return setStatus(`${r.name}: 공동주택 단지 데이터가 없는 지역입니다.`);
    }
    if ($s.value !== r.code || !apts) {
      $s.value = r.code;
      loadApts(false);
    }
  } catch (e) {
    console.warn(e);
  }
}

// 정적 모드: 지도 중심에서 가장 가까운 단지가 속한 지역 (3km 넘게 떨어지면 데이터 없음)
function locateStatic(x, y) {
  const kx = 111320 * Math.cos(y * Math.PI / 180), ky = 110540;
  let best = null, bestD = 3000;
  for (const r of regions) {
    for (const [px, py] of r.points) {
      const d = Math.hypot((px - x) * kx, (py - y) * ky);
      if (d < bestD) { bestD = d; best = r; }
    }
  }
  return best ? { code: best.code, name: best.name } : {};
}

// 정적 모드: 반경 1km로 받아 둔 카페를 현재 반경으로 거름
function applyRadius(raw, radius) {
  const items = raw.items.map(a => {
    if (a.error) return a;
    const cafes = a.cafes.filter(c => c.distance == null || c.distance <= radius);
    return { ...a, cafes, competitorCount: cafes.filter(c => c.group).length };
  });
  return { ...raw, items, radius };
}

async function fetchApts(code, radius) {
  if (!STATIC) {
    const res = await fetch(`/api/apts?sigungu=${code}&radius=${radius}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '단지 조회 실패');
    return data;
  }
  if (!rawApts[code]) {
    const res = await fetch(`data/apts_${code}.json`);
    if (!res.ok) throw new Error('이 지역은 아직 데이터가 없습니다.');
    rawApts[code] = await res.json();
  }
  return applyRadius(rawApts[code], radius);
}

async function loadApts(fit = true) {
  const code = $('sigungu').value;
  $('build-btn').hidden = true;
  if (!code) { apts = null; renderApts(); setStatus('지역을 선택하세요.'); return; }
  localStorage.setItem('sigungu', code);

  const seq = ++aptSeq;
  setStatus(STATIC ? '단지 정보를 불러오는 중…' : '단지 분석 중… (처음 분석하는 지역은 1~2분 걸릴 수 있습니다)');
  try {
    const data = await fetchApts(code, Number($('radius').value));
    if (seq !== aptSeq || mode !== 'apts') return;
    if (data.notBuilt) {
      apts = null;
      renderApts();
      if (data.job && data.job.status === 'running') return watchBuild(code);
      $('build-btn').hidden = false;
      setStatus(data.job && data.job.status === 'error'
        ? `수집 실패: ${data.job.message}` : '이 지역은 아직 데이터를 수집하지 않았습니다.', !!data.job);
      return;
    }
    apts = data;
    renderApts();
    const pts = apts.items.filter(a => a.loc);
    if (fit && pts.length) {
      const xs = pts.map(a => a.loc[0]), ys = pts.map(a => a.loc[1]);
      map.fitBounds(new naver.maps.LatLngBounds(
        new naver.maps.LatLng(Math.min(...ys), Math.min(...xs)),
        new naver.maps.LatLng(Math.max(...ys), Math.max(...xs))), { top: 40, right: 40, bottom: 40, left: 40 });
    }
  } catch (e) {
    if (seq !== aptSeq) return;
    setStatus(e.message, true);
  }
}

function watchBuild(code) {
  clearInterval(buildTimer);
  const tick = async () => {
    const job = await (await fetch(`/api/apts/build?sigungu=${code}`)).json();
    if (mode !== 'apts' || $('sigungu').value !== code) return clearInterval(buildTimer);
    if (job.status === 'running') return setStatus(`데이터 수집 중… ${job.message}`);
    clearInterval(buildTimer);
    if (job.status === 'error') { $('build-btn').hidden = false; return setStatus(`수집 실패: ${job.message}`, true); }
    loadApts();
  };
  buildTimer = setInterval(tick, 3000);
  tick();
}

async function startBuild() {
  const code = $('sigungu').value;
  $('build-btn').hidden = true;
  await fetch(`/api/apts/build?sigungu=${code}&start=1`);
  watchBuild(code);
}

// ---------- 초기화 ----------
function setMode(next) {
  mode = next;
  document.querySelectorAll('#modes button').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
  $('store-controls').hidden = mode !== 'stores';
  $('zone-controls').hidden = mode !== 'zones';
  $('apt-controls').hidden = mode !== 'apts';
  stores = [];
  zones = [];
  if (radiusCircle) { radiusCircle.setMap(null); radiusCircle = null; }
  clearMap();
  if (mode === 'apts' && !$('auto-region').checked) loadApts(); else refresh();
}

function onWeightChange() {
  $('w-iso-val').textContent = $wIso.value;
  $wLiving.value = 100 - Number($wIso.value);
  $('w-living-val').textContent = $wLiving.value;
  if (mode === 'zones') renderZones();
}

async function init() {
  try {
    let config = null;
    try {
      const r = await fetch('data/config.json');
      if (r.ok) config = await r.json();
    } catch (_) { /* 로컬 서버 모드 */ }
    STATIC = !!(config && config.static);
    if (!STATIC) config = await (await fetch('/api/config')).json();
    if (!config.naverClientId) throw new Error('.env 에 NAVER_MAP_CLIENT_ID 를 설정해 주세요.');
    await loadNaverScript(config.naverClientId, config.naverKeyParam);
  } catch (e) {
    setStatus(e.message, true);
    return;
  }

  map = new naver.maps.Map('map', {
    center: new naver.maps.LatLng(...DEFAULT_CENTER),
    zoom: STATIC ? 15 : 17,
  });
  infoWindow = new naver.maps.InfoWindow({ borderWidth: 1, anchorSize: new naver.maps.Size(10, 10) });

  // 현재 위치로 이동 (허용한 경우)
  if (navigator.geolocation) {
    navigator.geolocation.getCurrentPosition(
      pos => map.setCenter(new naver.maps.LatLng(pos.coords.latitude, pos.coords.longitude)),
      () => {},
      { timeout: 5000 }
    );
  }

  naver.maps.Event.addListener(map, 'idle', debounce(refresh, 300));
  naver.maps.Event.addListener(map, 'click', () => infoWindow.close());
  document.querySelectorAll('#modes button').forEach(b => b.addEventListener('click', () => {
    if (b.dataset.mode === mode) return;
    setMode(b.dataset.mode);
    if (mode === 'zones' && map.getZoom() > 16) map.setZoom(16); // 상권은 넓게 보는 편이 좋음
  }));
  $category.addEventListener('change', loadStores);
  $keyword.addEventListener('input', debounce(() => {
    const shown = renderStores();
    setStatus(`상가 ${shown}개 표시`);
  }, 200));
  $wIso.addEventListener('input', onWeightChange);

  for (const id of ['w-sub', 'w-zone', 'w-hh']) {
    $(id).addEventListener('input', () => { $(id + '-val').textContent = $(id).value; if (mode === 'apts') renderApts(); });
  }
  $('radius').addEventListener('input', () => { $('radius-val').textContent = $('radius').value; });
  $('radius').addEventListener('change', () => loadApts(false));
  $('show-excluded').addEventListener('change', renderApts);
  $('sigungu').addEventListener('change', () => {
    $('auto-region').checked = false;   // 직접 고르면 자동 선택 해제 (지도 이동 후 다른 구로 바뀌지 않게)
    loadApts(true);
  });
  $('auto-region').addEventListener('change', () => { if ($('auto-region').checked) locateRegion(); });
  $('build-btn').addEventListener('click', startBuild);
  if (STATIC) {
    // 상가·상권 모드는 공공데이터 API(인증키)가 필요해 정적 사이트에서는 숨김
    document.querySelectorAll('#modes button').forEach(b => { b.hidden = b.dataset.mode !== 'apts'; });
    $('build-btn').hidden = true;   // 정적 모드에서는 수집 불가 (notBuilt 응답이 없어 다시 보이지 않음)
    await loadSigunguList().catch(e => setStatus('지역 목록을 불러오지 못했습니다.', true));
    setMode('apts');
    return;
  }
  loadSigunguList().catch(console.warn);

  loadCategories();
  refresh();
}

init();
