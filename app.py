"""
SK B2B Fulfillment — PDF 파싱 API 서버 (클라우드 배포용)
"""
import io
import re
import os
from flask import Flask, request, jsonify
from flask_cors import CORS
import pdfplumber

app = Flask(__name__)
CORS(app)

# ★ 2026-09-14 버그 수정(현장 발견) — "Teen Recruitment Bag Kit" 같은 사은품/키트
#   SKU는 진짜 바코드가 없어서 "00000000abc"처럼 8자리 0 + 소문자 3글자로 된
#   placeholder 코드가 찍혀 있음. 기존 정규식은 숫자 사이에 낀 대문자(A-Z)만
#   바코드로 인식해서, 이 소문자 placeholder를 "바코드 없음"으로 판단 →
#   그 상품 줄이 안 끝난 것으로 오판하고 flush를 안 해서, 다음 상품 줄까지
#   같은 버퍼에 이어붙여 버림(SKU/상품명이 두 상품 것이 섞여서 하나로
#   합쳐지고, 바코드·수량도 뒤죽박죽되는 심각한 버그로 이어짐 — 현장에서
#   "Teen Recruitment Bag Kit SPACE KITTEN"(18개)과 "HYALURONIC CERAMIDE
#   JELLY CREAM 50ml"(20개)이 한 줄로 합쳐지는 사고로 발견됨).
#   → 6~10자리 숫자 + 소문자 2~4글자로 된 placeholder 바코드 패턴을 추가로
#   인식하도록 확장. 이제 이런 placeholder도 "바코드 찾음"으로 인정되어
#   정상적으로 그 자리에서 flush됨.
# ★ 2026-09-22 긴급 수정(현장 발견) — 위 수정으로도 못 잡는 또 다른 placeholder
#   형태 발견: "TEEN RECRUITMENT BAG KIT_CAKE MY DAY+GLOW EASY_..." (IDCS00-SETTCG)
#   상품의 바코드가 "63008507"처럼 숫자만 8자리이고 문자가 전혀 없음. 기존
#   패턴 중 어느 것도 이걸 못 잡아서(진짜 바코드는 12~14자리, 소문자 placeholder는
#   숫자+소문자 조합이어야 함) 이 줄도 flush 안 되고 다음 상품 줄과 하나로
#   합쳐지는 동일한 사고로 이어짐(현장: 40페이지 IDCS00-SETTCG 인식 불가).
#   → "5~11자리 순수 숫자"로 된 placeholder 바코드 패턴을 추가로 인식.
#   (진짜 바코드는 12자리 이상이라 길이로 안전하게 구분됨.)
#   ※ 이 정규식 확장 하나만으로 충분함이 실제 PDF(CG00000071, 335개 SKU)로
#   검증됨 — flush 타이밍 로직(아래 _merge_fine_rows_to_items)은 절대
#   건드리지 않는다. (같은 날 flush 타이밍을 "더 안전하게" 바꾸려다가 상품명이
#   2줄 이상인 상품 38개가 통째로 유실되는 훨씬 큰 사고를 낸 적이 있음 —
#   원인: 상품명이 길면 바코드 이미지 줄과 사람이 읽는 숫자 라벨 줄 사이에
#   pdfplumber가 빈 줄을 하나 끼워 넣는 경우가 있는데, "빈 줄이면 무조건
#   flush"로 바꾸면 진짜 바코드 숫자가 나오기도 전에 상품을 반쪽으로 끊어서
#   버리게 됨. flush 타이밍은 아래 원래 로직대로 "바코드를 실제로 찾을 때"만
#   빈 줄에서 flush하는 게 맞고, 이 정규식 확장은 그 "찾을 때"의 범위만
#   넓히는 것이라 안전함.)
BARCODE_RE = re.compile(r'\b(\d{2,4}[A-Z]{1,3}\d{6,12}|\d{12,14}|\d{6,10}[a-z]{2,4}|\d{5,11}|X\w{9,10})\b')
# ↑ 2026-07-09 수정: 순수 12~14자리 숫자 / ASIN(X+영숫자) 외에,
#   "880SG00002045" 처럼 숫자 사이에 2~3자리 영문(국가/타입 코드)이 낀
#   샘플·비매품(NOT FOR SALE) 상품용 특수 바코드 포맷도 인식하도록 확장.
#   이 포맷을 못 읽으면 해당 줄이 flush 안 되고 다음 상품 줄과 통째로
#   합쳐지는(SKU/수량 뒤섞임) 심각한 버그로 이어짐 — B0709-AM 배치에서 발견.
RACK_RE = re.compile(r'\b([A-Z]{2,3}-[A-Z]-\d{1,2}(?:-\d{1,2})?)\b')
INTEGER_RE = re.compile(r'^\d[\d,]*$')
INVOICE_RE = re.compile(r'\b(I[NM]\d{8}|CG\d{8,9})\b')
SHIP_DATE_LABEL = re.compile(r'Shipping\s*Date\s*[:\-]?\s*(\d{4}-\d{2}-\d{2})', re.I)
SHIP_VIA_RE = re.compile(r'Ship\s*Via\s*[:\-]?\s*(\S+)', re.I)


def extract_barcode(cell):
    if not cell:
        return None
    m = BARCODE_RE.search(cell)
    return m.group(1) if m else None


# ★ 2026-12-18 신규(현장: IN00505069 단독 오더 263개 → 262개) — 세트 상품처럼 바코드 칸에 숫자 대신 'SET' 같은 글자만 찍힌 줄.
#   예전엔 바코드로 인정하지 않아 (1) 유통기한 양식은 그 쪽 전체를 예전 방식으로 다시 읽고 (2) 예전 방식은 이 줄을 다음 상품 줄과
#   한 상품으로 합쳐 버렸음(SKU 'US_MTLG03-SETMECUS13-BS', 랙은 SET 것) → SET 1개가 사라지고 다음 상품의 SKU·랙도 틀림.
#   이제 바코드 칸이 정확히 아래 글자 중 하나면 '바코드 없는 상품'으로 인정하고, 바코드 자리에는 그 상품의 SKU 를 넣음
#   (작업자는 화면의 '바코드 수동 입력'에 SKU 를 입력해 검수). SKU 는 상품마다 달라서 다른 상품과 섞이지 않음.
#   이 글자가 없는 PDF 는 결과가 예전과 100% 같음.
NO_BARCODE_WORDS = {'SET', 'NONE', 'N/A', 'NOBARCODE', 'NO BARCODE'}


def is_no_barcode_word(cell):
    if not cell:
        return False
    return ' '.join(cell.split()).upper() in NO_BARCODE_WORDS


def extract_rack(cell):
    if not cell:
        return None
    m = RACK_RE.search(cell)
    return m.group(1) if m else None


def clean_text(cell):
    if not cell:
        return ''
    return ' '.join(cell.split())


def clean_sku(cell):
    if not cell:
        return ''
    # ★ 2026-08-17 긴급 수정(실사고 발견) — 같은 SKU가 PDF 안에서 줄바꿈되는지
    #   여부에 따라 원본 문서 자체의 대소문자가 다르게 나오는 경우가 실제로
    #   있음(예: 한 줄이면 "MECUSM10-SCr", 두 줄로 쪼개지면 "MECUSM10-SCR").
    #   이걸 그대로 두면 총량 리스트와 고객사 PDF가 같은 상품을 "다른 SKU"로
    #   인식해서, 대소문자가 어긋난 고객사만 스캔 배분 대상에서 조용히
    #   빠져버림(B2B_PickList_CG00000044: Uwajimaya INC 1개·JJ perfection
    #   10개가 이 문제로 누락됨). 항상 대문자로 통일해서 어떤 PDF에서
    #   왔든 같은 SKU면 반드시 같은 문자열이 되도록 함.
    return re.sub(r'\s+', '', cell.strip()).upper()


def parse_int(cell):
    if not cell:
        return 0
    m = INTEGER_RE.match(cell.strip())
    return int(m.group(0).replace(',', '')) if m else 0


def is_data_row(row):
    if not row or not row[0]:
        return False
    first = clean_sku(row[0])
    if first in ('SKU', 'TOTAL', ''):
        return False
    if not re.match(r'^[A-Za-z0-9_\-.]+$', first):
        return False
    return True


def parse_metadata(text):
    meta = {'invoice_no': None, 'customer': None, 'ship_date': None, 'ship_via': None}

    inv = INVOICE_RE.search(text)
    if inv:
        meta['invoice_no'] = inv.group(1)

    sd = SHIP_DATE_LABEL.search(text)
    if sd:
        meta['ship_date'] = sd.group(1)

    via = SHIP_VIA_RE.search(text)
    if via:
        v = via.group(1).upper()
        if v in ('UPS', 'FEDEX', 'DHL'):
            meta['ship_via'] = 'UPS'
        elif v in ('PU', 'PICKUP', 'PICK-UP'):
            meta['ship_via'] = 'PU'
        elif v in ('TK', 'TRUCK'):
            meta['ship_via'] = 'TK'
        else:
            meta['ship_via'] = v
    if not meta['ship_via'] and re.search(r'Customer\s*Pick\s*Up', text, re.I):
        meta['ship_via'] = 'PU'
    if not meta['ship_via']:
        meta['ship_via'] = 'UPS'

    EXCLUDE = re.compile(
        r'^(Shipment|Ship Via|Registrant|Req Date|Shipping Date|Double check|'
        r'Customer Pick Up|#\d Picking|Box QTY|BP wholesale|FIRST ORDER|SKU|'
        r'TOTAL|bar code|Q\'ty|Product name|Invc|Request|Stock)', re.I)
    # ★ 2026-11-06 수정(현장: 6번 슬롯에 고객명 대신 첫 상품명 "EYEPHALT") — 피킹 리스트 3번째 줄은 항상
    #   "<고객명> Ship Via: <방식>" 형식. 예전 규칙(40자 이하·영문자로 시작)이 "4B cosmetics (Nature collection)
    #   Ship Via: UPS"(숫자로 시작 + 46자)를 버리고 그다음 줄(상품명)을 고객명으로 썼음.
    #   → "Ship Via:" 앞에 고객명이 붙은 줄을 먼저 찾아 그 줄 전체를 씀(다른 고객사와 같은 모양). 없으면 예전 규칙 그대로.
    _lns = [l.strip() for l in text.split('\n') if l.strip()]
    for i, ln in enumerate(_lns):
        mv = re.match(r'^(.+?)\s+(Ship\s*Via\s*:.*)$', ln, re.I)
        if mv and re.search(r'[A-Za-z]', mv.group(1)) and len(ln) <= 120 and not EXCLUDE.search(ln):
            name, tail = mv.group(1).strip(), mv.group(2).strip()
            # 고객명이 길면 PDF에서 다음 줄로 넘어감(예: "K-Beauty ATX LLC (The Faceshop" + "Austin)") → 이어 붙임.
            #   다음 줄이 원래 오는 "#1 Picking"·"BP wholesale" 등(EXCLUDE)이면 붙이지 않음.
            nx = _lns[i + 1] if i + 1 < len(_lns) else ''
            if nx and len(nx) <= 40 and not EXCLUDE.search(nx) and not INVOICE_RE.match(nx) \
                    and re.search(r'[A-Za-z]', nx) and not re.search(r'Ship\s*Via', nx, re.I):
                name = name + ' ' + nx
            meta['customer'] = name + ' ' + tail
            return meta
    for ln in [l.strip() for l in text.split('\n') if l.strip()]:
        if len(ln) > 40 or len(ln) < 3:
            continue
        if EXCLUDE.search(ln):
            continue
        if INVOICE_RE.match(ln):
            continue
        if re.search(r'wholesale$', ln, re.I):
            continue
        ascii_ratio = sum(1 for c in ln if ord(c) < 128) / len(ln)
        if ascii_ratio < 0.85:
            continue
        if re.match(r'^[\d\s\-.,()]+$', ln):
            continue
        if not re.match(r'^[A-Za-z]', ln):
            continue
        meta['customer'] = ln
        break

    return meta


def _merge_fine_rows_to_items(fine_rows):
    HEADER_MARKERS = {
        'SKU', 'Product name', 'bar code', 'Invc', "Q'ty",
        'Request', 'Rack code', "Stock Q'ty", "(pick Q'ty)"
    }
    buf = {k: [] for k in ('sku', 'name', 'c2', 'c4', 'c5')}
    barcode_found = [False]  # 진짜 바코드 정규식에 매칭된 시점부터 True (★ 2026-12-18 — 'SET' 등 바코드 없는 상품 표시도 포함)
    results = []

    # ★ 2026-11-05 신규(CMS 이전 대응) — 새 CMS(wms.siliconii.com)의 피킹 리스트 PDF는 표 열 위치가 바뀜:
    #   예전: SKU(0) · 상품명(1) · bar code(2) · Invc(3) · Request(4) · Rack(5) · Stock(6)
    #   새것: SKU(0) · 상품명(1) · UPC(2) · (빈 열 3~5) · Invc(6) · Request(7) · Rack code(8) · Stock(9~)
    #   예전 고정 위치(4·5)로 읽으니 새 PDF에선 수량/랙이 비어서 상품 줄 대부분이 버려졌음
    #   (11/5 CG00000106: 실제 135줄 19,027개 → 111줄 10,509개만 인식).
    #   → 표 머리글(SKU / Product name / UPC·bar code / Request / Rack code)에서 열 위치를 찾아 씀.
    #   머리글을 못 찾으면 예전 위치 그대로(예전 PDF는 동작 변화 없음). flush 타이밍 로직은 그대로.
    col = {'sku': 0, 'name': 1, 'bc': 2, 'req': 4, 'rack': 5}
    found = {}
    # ★ 2026-12-15 신규 — 'Exp. Date' 열이 추가된 PDF(예: 12/15 Candy Doll IN00503634)는 열 폭이 바뀌어
    #   머리글 'Rack code' 가 'Rack' + 'code' 두 칸으로, 랙 값도 'BP' + '-F-05' 처럼 두 칸으로 쪼개짐
    #   → 'Rack code' 를 못 찾아 예전 고정 위치로 읽다가 상품 0줄. 이때만: 'Rack' 칸을 랙 시작 열로 쓰고,
    #   랙 값은 그 열부터 'Exp.' 열 전까지(없으면 끝까지) 이어 붙여 읽음. 'Rack code' 가 한 칸인 PDF는 예전과 100% 같음.
    rack_split = None
    exp_col = None
    for row in fine_rows[:8]:
        for i, c in enumerate(row or []):
            t = (c or '').strip()
            if t == 'Rack' and rack_split is None and i + 1 < len(row) and (row[i + 1] or '').strip() == 'code':
                rack_split = i
            if t == 'Exp.' and exp_col is None:
                exp_col = i
            if t == 'SKU' and 'sku' not in found: found['sku'] = i
            elif t == 'Product name' and 'name' not in found: found['name'] = i
            elif (t in ('UPC', 'bar code') or (t.startswith('UP') and len(t) <= 3)) and 'bc' not in found: found['bc'] = i  # 머리글도 'UP' + 'C' 로 쪼개질 때가 있음
            elif t == 'Request' and 'req' not in found: found['req'] = i
            elif t == 'Rack code' and 'rack' not in found: found['rack'] = i
    rack_join = False
    if 'rack' not in found and rack_split is not None and len(found) == 4:
        found['rack'] = rack_split
        rack_join = True
    new_layout = len(found) == 5
    if new_layout:
        col = found
    # 새 PDF는 세로 구분선이 없어 긴 바코드가 옆 열로 넘쳐 쪼개짐(예: '88094472' + '56221', 'X004D05' + 'WCF').
    # 새 형식에서만, 바코드 칸이 완전한 바코드가 아니면 바로 오른쪽(수량 열 전까지) 조각을 이어 붙임.
    FULL_BC = re.compile(r'^(\d{12,14}|X\w{9,10}|\d{2,4}[A-Z]{1,3}\d{6,12})$')

    def flush():
        nonlocal buf
        barcode = next((m.group(1) for c in buf['c2']
                         if (m := BARCODE_RE.search(c))), None)
        rack = next((m.group(1) for c in buf['c5']
                      if (m := RACK_RE.search(c))), None)
        req_qty = next((int(c.strip().replace(',', '')) for c in buf['c4']
                         if INTEGER_RE.match(c.strip())), None)
        sku = clean_sku(''.join(buf['sku']))
        name = clean_text(' '.join(buf['name']))
        if not barcode and sku and any(is_no_barcode_word(c) for c in buf['c2']):
            barcode = sku  # ★ 2026-12-18 — 바코드 없는 상품: SKU 를 바코드 자리에(수동 입력으로 검수)
        if barcode and rack and req_qty is not None and sku:
            results.append({'sku': sku, 'name': name, 'barcode': barcode,
                             'req_qty': req_qty, 'rack': rack})
        buf = {k: [] for k in ('sku', 'name', 'c2', 'c4', 'c5')}
        barcode_found[0] = False

    need = max(7, max(col.values()) + 1)
    for row in fine_rows:
        cells = [(c or '').strip() for c in row]
        if len(cells) < need:
            continue
        if any(c in HEADER_MARKERS for c in cells):
            continue
        if not any(cells):
            # ★ 2026-07-13 수정: 빈 줄(상품 사이 구분선) — 이미 진짜 바코드까지
            #   잡힌 상태라면 여기가 진짜 상품 경계. 예전엔 바코드를 찾는 즉시
            #   flush했는데, 실제 PDF 표는 바코드가 나온 뒤에도 상품명이 한두
            #   줄 더 이어지는 경우가 있어서(예: "...CAPSULE CREAM" 바코드까지
            #   나온 다음 줄에 "55g"가 더 있음) 그 마지막 이름 조각이 다음
            #   상품의 이름 버퍼로 새어 들어가는 버그가 있었음
            #   ("55g NIACINAMIDE TXA..." 처럼 표시되던 문제).
            #   → 바코드 발견 즉시 flush하지 않고, 그 다음 빈 줄을 만날 때까지
            #   이름을 계속 모은 뒤에 flush.
            #   ★ 2026-09-22 재확인 — "바코드 인식 여부와 무관하게 빈 줄에서
            #   무조건 flush"로 바꿔봤다가, 상품명이 2줄 이상인 상품은 바코드
            #   이미지 줄과 사람이 읽는 숫자 라벨 줄 사이에 pdfplumber가 빈
            #   줄을 하나 끼워 넣는 경우가 있어서(진짜 바코드 숫자가 나오기
            #   "전에" 끊어버려 상품이 통째로 유실되는 훨씬 큰 사고로 이어짐
            #   (실사고: CG00000071에서 38개 SKU 유실). barcode_found[0]
            #   조건은 원래대로가 정답 — 못 찾는 placeholder 포맷은 위
            #   BARCODE_RE 쪽 인식 범위를 넓혀서 해결한다.
            if barcode_found[0]:
                flush()
            continue
        c_sku, c_name, c_bc, c_req, c_rack = cells[col['sku']], cells[col['name']], cells[col['bc']], cells[col['req']], cells[col['rack']]
        if new_layout and c_bc and not FULL_BC.match(c_bc):
            extra = ''.join(cells[col['bc'] + 1:col['req']])
            if extra and re.fullmatch(r'[0-9A-Za-z]+', extra) and FULL_BC.match(c_bc + extra):
                c_bc = c_bc + extra
        if rack_join:
            _end = exp_col if (exp_col is not None and exp_col > col['rack']) else len(cells)
            c_rack = ''.join(cells[col['rack']:_end])
        if c_sku and barcode_found[0]:
            # 드물게 구분용 빈 줄 없이 바로 다음 상품 SKU 줄이 이어지는 경우 대비
            flush()
        if c_sku: buf['sku'].append(c_sku)
        if c_name: buf['name'].append(c_name)
        if c_bc:
            buf['c2'].append(c_bc)
            if BARCODE_RE.search(c_bc):
                barcode_found[0] = True
            elif is_no_barcode_word(c_bc) and buf['sku'] and (buf['c4'] or c_req):
                # ★ 2026-12-18 — 'SET' 등은 그 상품의 SKU 와 수량이 이미 나온 뒤일 때만 상품 경계로 인정
                #   (상품명 조각이 우연히 바코드 칸에 떨어져도 상품을 반쪽으로 끊지 않게 — 검토 반영)
                barcode_found[0] = True
        if c_req: buf['c4'].append(c_req)
        if c_rack: buf['c5'].append(c_rack)
    if any(buf.values()):
        flush()
    return results


def _parse_exp_layout_page(page):
    """★ 2026-12-15 신규 — 'Exp. Date'(유통기한) 열이 있는 새 양식 전용.
    이 양식은 상품마다 칸 테두리(사각형)가 있어, 선 기준 표 읽기(find_tables 기본값)로 읽으면 상품 1개가 1줄로 정확히 나옴
    (SKU 가 4줄로 줄바꿈돼도 'SKBOXS|0-|beautyba|gMD' 처럼 한 칸). 랙 값은 Request 칸 아래쪽과 다음 칸으로 쪼개져 있어 이어 붙임.
    머리글에 SKU 와 Exp. 가 모두 있는 표에서만 동작. 한 줄이라도 못 읽으면 None → 예전 방식으로 읽음(조용한 누락 방지)."""
    try:
        tables = page.find_tables()
    except Exception:
        return None
    for tbl in tables:
        rows = tbl.extract() or []
        hi = None
        for k, row in enumerate(rows[:3]):
            cells = [(c or '') for c in row]
            if cells and cells[0].strip() == 'SKU' and any('Exp.' in c for c in cells):
                hi = k
                break
        if hi is None:
            continue
        hdr = [(c or '') for c in rows[hi]]
        c_req = next((i for i, c in enumerate(hdr) if 'Request' in c.split('\n')), None)
        c_exp = next((i for i, c in enumerate(hdr) if 'Exp.' in c), None)
        c_bc = next((i for i, c in enumerate(hdr) if c.strip() in ('UPC', 'bar code')), None)
        c_name = next((i for i, c in enumerate(hdr) if c.strip() == 'Product name'), None)
        if None in (c_req, c_exp, c_bc, c_name) or not (c_bc < c_req < c_exp):
            return None
        # ★ 2026-12-22 — 바코드가 길어(예: 880SG00002045) 상품 칸이 여러 줄로 나뉘는 PDF(IN00506001 무료샘플):
        #   SKU 칸이 None 인 줄은 바로 위 상품의 이어지는 줄 → 위 줄에 칸별로 이어 붙임.
        #   (예전엔 이런 줄이 있으면 이 함수 전체가 None → 예전 방식으로도 못 읽어 0줄. 정상 PDF는 이런 줄이 없어 결과 동일)
        merged = []
        for row in rows[hi + 1:]:
            if row and row[0] is None and merged:
                prev = merged[-1]
                for j, c in enumerate(row):
                    if j < len(prev) and c and c.strip():
                        prev[j] = (prev[j] + '\n' + c) if prev[j] else c
                continue
            merged.append([(c or '') for c in row])
        c_invc = next((i for i, c in enumerate(hdr) if 'Invc' in c.split('\n')), None)
        out = []
        for cells in merged:
            if len(cells) <= c_exp:
                continue
            first = cells[0].strip()
            if not any(c.strip() for c in cells):
                continue
            if first.upper().startswith('TOTAL'):
                continue
            sku = clean_sku(''.join(x.strip() for x in cells[0].split('\n')))
            name = clean_text(' '.join(x.strip() for x in cells[c_name].split('\n')))
            _bc_txt = ''.join(x.strip() for x in cells[c_bc].split('\n'))
            bcm = BARCODE_RE.search(_bc_txt)
            if not bcm and _bc_txt and c_invc is not None and c_bc < c_invc < c_req:
                # ★ 2026-12-22 — 긴 바코드 뒷부분이 옆 Invc 칸으로 넘침('880SG0000' + '2045'). Invc 칸 첫 줄(수량) 뒤 조각을 이어 붙여
                #   완전한 바코드 모양일 때만 인정(바코드를 이미 읽은 상품은 그대로)
                for _x in [x.strip() for x in cells[c_invc].split('\n') if x.strip()][1:]:
                    if re.fullmatch(r'[0-9A-Za-z]+', _x) and re.fullmatch(r'\d{12,14}|X\w{9,10}|\d{2,4}[A-Z]{1,3}\d{6,12}', _bc_txt + _x):
                        bcm = BARCODE_RE.search(_bc_txt + _x)
                        break
            _nobc = (not bcm) and is_no_barcode_word(cells[c_bc])  # ★ 2026-12-18 — 'SET' 등 바코드 없는 상품
            rlines = [x.strip() for x in cells[c_req].split('\n') if x.strip()]
            req = next((int(x.replace(',', '')) for x in rlines if INTEGER_RE.match(x)), None)
            rest = [x for x in rlines if not INTEGER_RE.match(x)]
            rack_txt = ''.join(rest) + ''.join(''.join(x.strip() for x in cells[j].split('\n')) for j in range(c_req + 1, c_exp))
            rkm = RACK_RE.search(rack_txt)
            if not (sku and (bcm or _nobc) and rkm and req is not None):
                return None
            out.append({'sku': sku, 'name': name, 'barcode': bcm.group(1) if bcm else sku, 'req_qty': req, 'rack': rkm.group(1)})
        return out
    return None


def parse_pdf_bytes(pdf_bytes):
    # ↑ 2026-07-13 수정: 기존엔 (barcode, rack, req_qty, sku) 값이 완전히
    #   같은 두 줄을 무조건 "중복 추출 오류"로 보고 하나를 버렸음.
    #   그런데 서로 다른 진짜 주문 두 건이 우연히 "같은 상품+같은 랙+같은
    #   수량"이 되는 경우(예: 오늘 CG0000018의 US_CTS12-CU, AbibS20-Tpad 등)
    #   에도 똑같이 걸려서 실제 데이터가 삭제됨 → 총량 22,696 vs 고객사
    #   22,686 (차이 -10) 불일치의 정확한 원인이었음.
    #   → 줄 "내용"이 아니라 표(table)의 화면상 위치(bbox)로만 중복을
    #   판단하도록 변경. pdfplumber가 겹치는 영역을 두 번 인식해서 같은
    #   표를 두 번 뽑아내는 진짜 추출 오류만 걸러지고, 값이 우연히 같은
    #   서로 다른 정상 줄은 더 이상 삭제되지 않음.
    items = []
    all_text = []
    table_settings = {"vertical_strategy": "lines", "horizontal_strategy": "text"}

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text() or ''
            all_text.append(page_text)

            seen_bboxes = set()
            _exp_items = _parse_exp_layout_page(page)  # ★ 2026-12-15 — 유통기한 열 양식이면 이 결과를 씀(아니면 None → 예전과 같음)
            if _exp_items:
                items.extend(_exp_items)
                try:
                    page.close()
                except Exception:
                    pass
                continue
            found_tables = page.find_tables(table_settings=table_settings)
            found_any = False
            for tbl in found_tables:
                bbox_key = tuple(round(x, 1) for x in tbl.bbox)
                if bbox_key in seen_bboxes:
                    continue
                seen_bboxes.add(bbox_key)
                table = tbl.extract()
                for item in _merge_fine_rows_to_items(table):
                    found_any = True
                    items.append(item)

            if not found_any:
                found_tables2 = page.find_tables()
                for tbl in found_tables2:
                    bbox_key = tuple(round(x, 1) for x in tbl.bbox)
                    if bbox_key in seen_bboxes:
                        continue
                    seen_bboxes.add(bbox_key)
                    table = tbl.extract()
                    for row in table:
                        if not is_data_row(row) or len(row) < 7:
                            continue
                        sku = clean_sku(row[0])
                        name = clean_text(row[1])
                        barcode = extract_barcode(row[2])
                        req_qty = parse_int(row[4])
                        rack = extract_rack(row[5])
                        if not barcode or not rack:
                            continue
                        items.append({
                            'sku': sku, 'name': name, 'barcode': barcode,
                            'req_qty': req_qty, 'rack': rack,
                        })
            # ★ 2026-11-24 긴급 수정(현장: 63쪽 총량 리스트 CG00000137 업로드가 "Failed to fetch"로 튕김)
            #   pdfplumber 는 읽은 페이지의 글자·선 정보를 문서를 닫을 때까지 메모리에 계속 쌓아 둠(1쪽당 약 12MB).
            #   63쪽이면 약 800MB → Render 무료 서버 한도(512MB)를 넘어 서버가 강제 종료 → 화면엔 "Failed to fetch".
            #   (약 35쪽 이하 PDF는 한도 안이라 그동안은 문제 없었음.)
            #   → 한 페이지를 다 읽으면 그 페이지의 내부 데이터를 바로 비움. 읽는 결과는 100% 같음(실제 PDF로 확인: 843줄 동일),
            #   최대 메모리 802MB → 67MB.
            try:
                page.close()
            except Exception:
                try:
                    page.flush_cache()
                except Exception:
                    pass
    meta = parse_metadata('\n'.join(all_text))
    # ★ 2026-12-18 신규 — PDF 마지막의 'TOTAL 263 263 ...'(Invc 합계 · Request 합계)와 읽은 수량 합계를 함께 돌려줌(확인용, 화면은 아직 안 씀).
    try:
        _tm = re.findall(r'^\s*TOTAL\s+([\d,]+)\s+([\d,]+)', '\n'.join(all_text), re.M)
        # 합계 줄이 정확히 1개이고 읽은 상품이 있을 때만(여러 개면 어느 것이 전체인지 모르므로 비교 안 함)
        meta['pdf_total_req'] = int(_tm[0][1].replace(',', '')) if (len(_tm) == 1 and items) else None
    except Exception:
        meta['pdf_total_req'] = None
    meta['parsed_total_req'] = sum(int(x.get('req_qty') or 0) for x in items)
    meta['total_mismatch'] = bool(meta['pdf_total_req'] is not None and meta['pdf_total_req'] != meta['parsed_total_req'])
    return {'items': items, 'meta': meta}


@app.route('/')
def health():
    return jsonify({'status': 'ok', 'service': 'SK Fulfillment PDF Parser', 'version': '1.0'})


@app.route('/api/parse', methods=['POST'])
def parse():
    try:
        if 'pdf' not in request.files:
            return jsonify({'error': 'PDF 파일이 없습니다'}), 400
        f = request.files['pdf']
        pdf_bytes = f.read()
        result = parse_pdf_bytes(pdf_bytes)
        result['filename'] = f.filename
        return jsonify(result)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
