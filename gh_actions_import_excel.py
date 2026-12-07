"""
GitHub Actions 전용: incoming/ 폴더에 올라온 경제발표 파일을 자동으로 경제발표 시트에 반영
- 로컬 import_excel.py의 auto_import_all()과 동일한 로직 (정규화된 중복 체크 포함)
- 파일 이동(incoming → imported)은 워크플로 yml에서 git mv로 처리
- 2026-08-31 추가: 하나HTS(.xlsx, 진짜 엑셀 바이너리)와 영웅문(.xls, 실제로는 HTML 문서)
  두 포맷을 모두 자동 판별해서 처리함 (하나HTS 로그인 화면 문제로 영웅문으로 소스 전환)

사용법:
  python gh_actions_import_excel.py <파일경로>
"""

import sys
import re
import time
import pytz
import pandas as pd
from datetime import datetime
from bs4 import BeautifulSoup

from google_sheet import get_client

SPREADSHEET_ID = "1XJAcEoUpCUs63VzhebyuXaBBeuNLSs7KAeqbPq-EA_0"
SHEET_NAME = "경제발표"
WEEKDAYS_KO = ["월", "화", "수", "목", "금", "토", "일"]

QUARTER_TO_MONTH = {"1분기": "3월", "2분기": "6월", "3분기": "9월", "4분기": "12월"}

# 2026-09-07 추가 (재인님 리포트 - 9/7 유로존 GDP/고용 발표가 시트에 안 들어간 문제):
# 기존엔 "국가"가 "미국"인 행만 가져오고 나머지는 전부 조용히 버렸음. 하나HTS 파일은 유로존을
# "유로 지역"으로, 영웅문 파일은 "유로존"으로 다르게 표기해서 두 값 다 허용 목록에 넣고,
# 시트에는 항상 "유로존"으로 통일해서 씀 (기존 수기입력 데이터도 "유로존" 표기라 일관성 유지).
COUNTRY_ALLOWLIST = {"미국", "유로존", "유로 지역"}
COUNTRY_DISPLAY = {"유로 지역": "유로존"}

# 2026-09-16 추가 (재인님 리포트 - 경제발표 시트가 1155행에서 그리드 한계에 부딪혀
# 업로드 374건 중 120건만 기록되고 나머지 254건이 유실된 채 스크립트 자체가 죽어버린 사고):
# ws.update()는 대상 범위가 시트의 현재 행/열 한계 밖이면 그냥 에러를 던지고, 구글시트는
# append처럼 알아서 행을 늘려주지 않음. 그래서 쓰기 전에 필요한 행 수를 미리 계산해서
# 부족하면 add_rows()로 먼저 늘려놓는다. 다음번에도 여유가 남도록 여분(ROW_BUFFER)도 같이 늘림.
ROW_BUFFER = 200


def _ensure_enough_rows(ws, needed_last_row: int):
    """시트의 실제 행 수(ws.row_count)가 needed_last_row보다 작으면 자동으로 늘린다."""
    if ws.row_count < needed_last_row:
        rows_to_add = (needed_last_row - ws.row_count) + ROW_BUFFER
        print(f"   📐 시트 행 부족 감지 (현재 {ws.row_count}행, 필요 {needed_last_row}행) "
        f"→ {rows_to_add}행 추가") 
        ws.add_rows(rows_to_add)


def _normalize_country(raw: str) -> str:
    raw = (raw or "").strip()
    return COUNTRY_DISPLAY.get(raw, raw)


# ── 하나HTS 포맷 (진짜 xlsx, 컬럼: 날짜(YYYY/MM/DD)/시간/국가/표시/발표월(날짜형)) ──

def _get_month_prefix_hana(publish_month_str: str) -> str:
    """발표월이 날짜 문자열(예: '2026-07-01')로 오는 경우 월을 추출"""
    try:
        if publish_month_str and len(publish_month_str) >= 7:
            month = int(publish_month_str[5:7])
            return f"{month}월 "
    except Exception:
        pass
    return ""


def _parse_row_hana(row):
    try:
        date_str = str(row.get("날짜", "")).strip()
        time_str = str(row.get("시간", "")).strip()
        name = str(row.get("표시", "")).strip()
        pub_month = str(row.get("발표월", "")).strip()
        country = _normalize_country(str(row.get("국가", "")))
        if not date_str or not name:
            return None
        date_obj = datetime.strptime(date_str[:10], "%Y/%m/%d")
        date_formatted = date_obj.strftime("%Y/%m/%d")
        weekday_ko = WEEKDAYS_KO[date_obj.weekday()]
        time_formatted = time_str[:5] if time_str and len(time_str) >= 5 else "00:00"
        month_prefix = _get_month_prefix_hana(pub_month)
        full_name = f"{month_prefix}{name}"
        return {"date": date_formatted, "weekday": weekday_ko, "time": time_formatted,
                "country": country, "name": full_name}
    except Exception:
        return None


def _load_events_hana(filepath):
    """하나HTS 포맷: 진짜 엑셀 바이너리. 실패하면 예외를 던져서 영웅문 포맷 시도로 넘어감."""
    df = pd.read_excel(filepath, dtype=str).fillna("")
    print(f"   (하나HTS 형식으로 인식) 총 {len(df)}행 로드")
    df_filtered = df[df["국가"].isin(COUNTRY_ALLOWLIST)]
    print(f"   국가 필터 후(미국+유로존): {len(df_filtered)}행")
    events = []
    for _, row in df_filtered.iterrows():
        parsed = _parse_row_hana(row)
        if parsed:
            events.append(parsed)
    return events


# ── 영웅문(키움 HTS) 포맷 (HTML 문서를 .xls로 저장, 컬럼: 날짜(MM-DD)/시간/통화/국가아이콘/
#    국가명/발표월(텍스트, 예: '7월'·'2분기')/지표/중요도(별)/방향아이콘/실제치/예상치/이전치) ──

def _normalize_month_prefix_kiwoom(pub_month: str) -> str:
    pub_month = (pub_month or "").strip()
    if not pub_month:
        return ""
    pub_month = QUARTER_TO_MONTH.get(pub_month, pub_month)
    return f"{pub_month} "


def _infer_year_kiwoom(month: int) -> int:
    """영웅문 포맷은 날짜에 연도가 없음(예: '08-03') → 오늘 날짜 기준으로 연도를 추정.
    다운로드 시점(오늘) 대비 6개월 이상 차이나면 연도 경계를 넘은 것으로 보정."""
    today = datetime.now()
    year = today.year
    if month < today.month - 6:
        year += 1
    elif month > today.month + 6:
        year -= 1
    return year


def _parse_row_kiwoom(date_str, time_str, pub_month, name, country):
    try:
        if not date_str or not name:
            return None
        m = re.match(r"(\d{1,2})-(\d{1,2})", date_str.strip())
        if not m:
            return None
        month, day = int(m.group(1)), int(m.group(2))
        year = _infer_year_kiwoom(month)
        date_obj = datetime(year, month, day)
        date_formatted = date_obj.strftime("%Y/%m/%d")
        weekday_ko = WEEKDAYS_KO[date_obj.weekday()]
        time_str = (time_str or "").strip()
        time_formatted = time_str[:5] if len(time_str) >= 5 else "00:00"
        month_prefix = _normalize_month_prefix_kiwoom(pub_month)
        full_name = f"{month_prefix}{name.strip()}"
        return {"date": date_formatted, "weekday": weekday_ko, "time": time_formatted,
                "country": _normalize_country(country), "name": full_name}
    except Exception:
        return None


def _load_events_kiwoom(filepath):
    """영웅문 포맷: 실제로는 HTML 문서. <table>을 직접 파싱함.
    컬럼 순서(고정): 0=날짜 1=시간 2=통화 3=국가아이콘 4=국가명 5=발표월 6=지표
                     7=중요도(별) 8=방향아이콘 9=실제치 10=예상치 11=이전치"""
    with open(filepath, encoding="utf-8-sig", errors="ignore") as f:
        soup = BeautifulSoup(f.read(), "html.parser")
    table = soup.find("table")
    if table is None or table.find("tbody") is None:
        raise ValueError("표(<table>)를 찾을 수 없음 - 지원하지 않는 파일 형식")

    rows = table.find("tbody").find_all("tr")
    print(f"   (영웅문 형식으로 인식) 총 {len(rows)}행 로드")

    events = []
    kept_count = 0
    for tr in rows:
        tds = tr.find_all("td")
        if len(tds) < 12:
            continue
        date_str = tds[0].get_text(strip=True)
        time_str = tds[1].get_text(strip=True)
        country = tds[4].get_text(strip=True)  # 국기 아이콘(tds[3]) 다음 칸에 실제 국가명
        pub_month = tds[5].get_text(strip=True)
        name = tds[6].get_text(strip=True)
        # 2026-09-07 수정: "미국"만 남기고 나머지(유로존 포함)를 전부 버리던 필터를
        # COUNTRY_ALLOWLIST 기준으로 완화 (재인님 리포트 - 9/7 유로존 GDP/고용 발표 누락 건)
        if country not in COUNTRY_ALLOWLIST:
            continue
        kept_count += 1
        parsed = _parse_row_kiwoom(date_str, time_str, pub_month, name, country)
        if parsed:
            events.append(parsed)
    print(f"   국가 필터 후(미국+유로존): {kept_count}행")
    return events


def load_events(filepath):
    """하나HTS(xlsx)로 먼저 시도하고, 실패하면 영웅문(HTML .xls)로 재시도"""
    try:
        return _load_events_hana(filepath)
    except Exception as e:
        print(f"   ℹ️ 하나HTS(xlsx) 형식 아님 ({type(e).__name__}: {e}) → 영웅문 형식으로 재시도")
        return _load_events_kiwoom(filepath)


# ── 공통: 중복 체크 & 시트 기록 ──

def _normalize_date(date_str: str) -> str:
    s = str(date_str).strip().split(" ")[0]
    s = re.sub(r"[.\-]", "/", s)
    parts = [p for p in s.split("/") if p.strip() != ""]
    if len(parts) == 3:
        try:
            y, m, d = (int(p) for p in parts)
            return f"{y:04d}/{m:02d}/{d:02d}"
        except ValueError:
            pass
    return s


def _normalize_time(s: str) -> str:
    s = str(s).strip()
    parts = s.split(":")
    if len(parts) >= 2:
        try:
            h, m = int(parts[0]), int(parts[1])
            return f"{h:02d}:{m:02d}"
        except ValueError:
            pass
    return s


def _normalize_text(s: str) -> str:
    return " ".join(str(s).strip().split())


def _make_key(date_str, time_str, name_str) -> str:
    return f"{_normalize_date(date_str)}_{_normalize_time(time_str)}_{_normalize_text(name_str)}"


def main():
    if len(sys.argv) < 2:
        print("사용법: python gh_actions_import_excel.py <파일경로>")
        sys.exit(1)

    filepath = sys.argv[1]
    print(f"📂 파일 읽는 중: {filepath}")
    events = load_events(filepath)
    print(f"   파싱 완료: {len(events)}건")

    if not events:
        print("   ⚠️ 유효한 데이터 없음")
        return

    client = get_client()
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    ws = spreadsheet.worksheet(SHEET_NAME)

    existing = ws.get_all_values()
    existing_keys = set()
    for row in existing[2:]:
        if len(row) >= 6:
            existing_keys.add(_make_key(row[1], row[3], row[5]))

    new_rows = []
    for e in events:
        key = _make_key(e["date"], e["time"], e["name"])
        if key not in existing_keys:
            new_rows.append([e["date"], e["weekday"], e["time"], e["country"], e["name"], ""])
            existing_keys.add(key)

    if not new_rows:
        print("   ℹ️ 추가할 신규 데이터 없음 (모두 중복)")
        return

    # 2026-09-02 수정 (버그 픽스 - 재인님 리포트): 기존엔 ws.append_rows()로 "알아서 맨 끝에
    # 추가해라"라고 맡겼는데, 이 시트는 A열이 전부 빈칸이라 구글 시트 API가 "기존 표가 어디서
    # 끝나는지"를 잘못 판단해서 헤더(3행) 바로 다음(4행)에 새 데이터를 덮어써버리는 사고가 있었음
    # (8월 재업로드 때 원래 있던 1월 데이터 20줄이 새 8월 데이터로 덮어써짐 - 데이터 유실).
    # 이제는 "몇 번째 행부터 쓸지"를 직접 계산해서 정확히 그 위치에만 쓰도록 수정함 - 자동 감지에
    # 의존하지 않으므로, 재인님이 가끔 하시는 "시트 싹 지우고 재업로드"에도 안전하게 동작함
    # (지웠으면 existing이 짧아지고, 그만큼 next_row도 자동으로 앞당겨짐).
    # A열은 빈칸이라 실제 데이터는 B열(날짜)부터 시작 - 그래서 목적지 범위도 B열부터 지정.
    next_row = len(existing) + 1
    print(f"   📍 다음 빈 행 계산: 현재 마지막 데이터 행={len(existing)} → {next_row}행부터 씀")

    # 2026-09-16 추가: 쓰기 전에 필요한 총 행 수까지 시트가 확보돼 있는지 확인 (부족하면 자동으로 늘림)
    last_needed_row = next_row + len(new_rows) - 1
    _ensure_enough_rows(ws, last_needed_row)
    batch_size = 20
    added = 0
    for i in range(0, len(new_rows), batch_size):
        batch = new_rows[i:i + batch_size]
        end_row = next_row + len(batch) - 1
        ws.update(f"B{next_row}:G{end_row}", batch, value_input_option="USER_ENTERED")
        print(f"   ✏️ {next_row}행 ~ {end_row}행에 {len(batch)}건 기록")
        next_row = end_row + 1
        added += len(batch)
        if i + batch_size < len(new_rows):
            time.sleep(2)

    print(f"   ✅ {added}건 추가됨 (기존 데이터 보존)")

    # 2026-12-08 추가 (재인님 요청): 새 데이터가 맨 아래(12/31 뒤)에 붙어서 날짜 순서가 섞이던 문제
    # → 업로드가 끝나면 바로 날짜·시간 순 정렬 + 이번 달 이전 행 숨기기까지 자동으로 처리.
    # (구글시트의 📅 경제발표 메뉴 "정렬 + 지난달 숨기기 + 오늘로 이동"과 같은 동작, 커서 이동만 제외)
    # 정렬이 실패해도 데이터 추가는 이미 끝났으므로 업로드 자체는 실패 처리하지 않음.
    try:
        organize_sheet(spreadsheet, ws)
    except Exception as ex:
        print(f"   ⚠️ 자동 정렬/숨기기 실패 (데이터 추가는 정상 완료): {ex}")


# ───────────── 2026-12-08 추가: 업로드 후 자동 정렬 + 지난달 숨기기 ─────────────
KST = pytz.timezone("Asia/Seoul")
DATA_FIRST_ROW = 4          # 3행 = 머리글, 4행부터 데이터
NO_DATE_KEY = 99999999 * 10000  # 날짜 없는 행은 맨 아래로


def _date_num(text: str):
    """'2026/09/30', '2026-09-30', '2026.9.30' → 20260930 (못 읽으면 None)"""
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", text or "")
    if not m:
        return None
    return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))


def _minutes(text: str) -> int:
    """'22:30', '0:30', '오후 10:30' → 분 단위 (못 읽으면 0)"""
    s = text or ""
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return 0
    h = int(m.group(1))
    if re.search(r"오후|PM", s, re.I) and h < 12:
        h += 12
    if re.search(r"오전|AM", s, re.I) and h == 12:
        h = 0
    return h * 60 + int(m.group(2))


def _sort_key(row) -> int:
    d = _date_num(row[1] if len(row) > 1 else "")   # B열 날짜
    if d is None:
        return NO_DATE_KEY
    return d * 10000 + _minutes(row[3] if len(row) > 3 else "")  # D열 시간


def organize_sheet(spreadsheet, ws):
    """경제발표 시트를 날짜·시간 순으로 정렬하고, 이번 달 1일 이전 행은 숨긴다."""
    values = ws.get_all_values()  # 화면에 보이는 값 그대로 (날짜/시간 형식 상관없이 읽힘)

    # B열 기준 실제 데이터 마지막 행
    last = 0
    for i in range(len(values) - 1, DATA_FIRST_ROW - 2, -1):
        row = values[i]
        if len(row) > 1 and row[1].strip():
            last = i + 1
            break
    if last < DATA_FIRST_ROW:
        return

    keys = [[_sort_key(r)] for r in values[DATA_FIRST_ROW - 1:last]]
    sid = ws.id

    # 1) 정렬: G열 오른쪽에 임시 열(H) 끼워 넣기 → 정렬 키 기록 → B:H 정렬(행 색칠도 같이 이동) → 임시 열 삭제
    spreadsheet.batch_update({"requests": [{"insertDimension": {
        "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": 7, "endIndex": 8},
        "inheritFromBefore": False}}]})
    try:
        ws.update(f"H{DATA_FIRST_ROW}:H{last}", keys, value_input_option="RAW")
        spreadsheet.batch_update({"requests": [{"sortRange": {
            "range": {"sheetId": sid,
                      "startRowIndex": DATA_FIRST_ROW - 1, "endRowIndex": last,
                      "startColumnIndex": 1, "endColumnIndex": 8},
            "sortSpecs": [{"dimensionIndex": 7, "sortOrder": "ASCENDING"}]}}]})
    finally:
        spreadsheet.batch_update({"requests": [{"deleteDimension": {
            "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": 7, "endIndex": 8}}}]})
    print(f"   🔃 {DATA_FIRST_ROW}행 ~ {last}행 날짜·시간 순 정렬 완료")

    # 2) 숨기기: 먼저 전부 보이게 한 뒤, 이번 달 1일 이전 행만 숨김 (달이 바뀌어도 다시 계산됨)
    month_start_key = int(datetime.now(KST).strftime("%Y%m") + "01") * 10000
    hide_count = sum(1 for k in keys if k[0] < month_start_key)
    requests = [{"updateDimensionProperties": {
        "range": {"sheetId": sid, "dimension": "ROWS",
                  "startIndex": DATA_FIRST_ROW - 1, "endIndex": last},
        "properties": {"hiddenByUser": False}, "fields": "hiddenByUser"}}]
    if hide_count > 0:
        requests.append({"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "ROWS",
                      "startIndex": DATA_FIRST_ROW - 1,
                      "endIndex": DATA_FIRST_ROW - 1 + hide_count},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})
    spreadsheet.batch_update({"requests": requests})
    print(f"   🙈 이번 달 이전 {hide_count}행 숨김 ({DATA_FIRST_ROW}행 ~ {DATA_FIRST_ROW + hide_count - 1}행)")


if __name__ == "__main__":
    main()
