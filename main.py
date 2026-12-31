import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
import requests
from bs4 import BeautifulSoup

# 強制 Log 即時印出，不等待 Buffer
sys.stdout.reconfigure(line_buffering=True)

# 從 GitHub Secrets 讀取設定
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN")

# 讀取並彙整多個 Telegram Chat ID
tg_ids = []
if os.environ.get("TG_CHAT_ID"):
    tg_ids.append(os.environ.get("TG_CHAT_ID").strip())
if os.environ.get("TG_CHAT_ID_2"):
    tg_ids.append(os.environ.get("TG_CHAT_ID_2").strip())

TG_CHAT_ID = ",".join(tg_ids) if tg_ids else None

DAYS_AHEAD = 45  # 統計天數設定為 45 天
EXCLUDE_TRAINS = []
STATE_FILE = "last_trains.json"

# 每筆車次資料（list）各位置的意義：讀、寫都用這些名字，不要直接寫數字
(
    IDX_TRAIN_NO, IDX_TRAIN_NUM, IDX_DATE, IDX_START_STN, IDX_START_TIME,
    IDX_END_STN, IDX_END_TIME, IDX_STATUS, IDX_STOPS, IDX_TYPE, IDX_NOTE,
    IDX_LINE_TYPE, IDX_RUN_DATES, IDX_RAW_NOTE,
) = range(14)
ROW_LEN = 14

def parse_note_dates(note):
    """
    解析備註中「月 + 日期清單」的寫法，回傳 {(月, 日), ...}。
    支援：11月 14-15、21-22、28-29日及12月5-6、12-13日(共10天)
          （月與數字間可有空白；日期可用「-」表示範圍，「、」「及」分隔）
    只吃每個「?月」後面連續的「數字／範圍／分隔符」，遇到括號或文字就停，
    因此「(共10天)」的 10 不會被誤認成日期。
    """
    result = set()
    if not note:
        return result
    parts = re.split(r"(\d{1,2})\s*月", note)
    # parts = [前文, 月, 後文, 月, 後文, ...]
    for i in range(1, len(parts) - 1, 2):
        month = int(parts[i])
        if not 1 <= month <= 12:
            continue
        m = re.match(r"[\s\d\-~～－–、,，及和日]*", parts[i + 1])
        seg = m.group(0) if m else ""
        for a, b in re.findall(r"(\d{1,2})(?:\s*[-~～－–]\s*(\d{1,2}))?", seg):
            start = int(a)
            end = int(b) if b else start
            if start > end:
                start, end = end, start
            for day in range(start, end + 1):
                if 1 <= day <= 31:
                    result.add((month, day))
    return result


def has_minguo_date(note):
    """備註含「民國115年11月19」這類民國紀年的年月日寫法（延長行駛的備註一定帶日期）"""
    return bool(re.search(r"民國\s*\d+\s*年\s*\d+\s*月\s*\d+", note))


def is_extra_train(train_type, note, train_num):
    # 專車、專開一律不抓（車種或備註出現皆排除）
    if any(k in train_type or k in note for k in ("專車", "專開")):
        return False
    # 備註有「增停」或「民國x年x月x」就抓
    if "增停" in note or has_minguo_date(note):
        return True
    # 備註有「?月?」格式（例如 12月5日、11月19、21日、12月5-6日），或車次在 6000~6999 之間
    has_date = bool(re.search(r"\d+月\s*\d+", note))
    return has_date or (6000 <= train_num <= 6999)


def parse_run_dates(raw_note, ref_date_str):
    """
    備註「行駛」前面若是純日期清單，就解析成完整的 ISO 日期清單。
    例：民國115年11月20、22日,民國115年12月4、6、11、13、18、20日行駛。
    →  ['2026-11-20', '2026-11-22', '2026-12-04', ...]
    TDX 有時只在其中一天回傳該車次，但備註已寫出全部行駛日，這裡用來補齊。

    只在「行駛」前面全是日期寫法時才展開；「每日行駛」「週一至週五行駛」、
    「11月1日至12月31日每日行駛」這類寫法一律不展開（回傳空清單）。
    """
    if not raw_note or "行駛" not in raw_note:
        return []
    head = raw_note.split("行駛", 1)[0].strip()
    # 純度檢查：去掉「民國x年」後，只能剩數字、月、日與分隔符號
    probe = re.sub(r"民國\s*\d+\s*年", "", head)
    if "月" not in probe or not re.fullmatch(r"[\s\d月日、,，及和\-~～－–]+", probe):
        return []

    try:
        ref = datetime.strptime(ref_date_str, "%Y-%m-%d")
    except ValueError:
        return []

    tokens = re.split(r"(?:民國\s*(\d+)\s*年\s*)?(\d{1,2})\s*月", head)
    # tokens = [前文, 民國年或None, 月, 後文, 民國年或None, 月, 後文, ...]
    out = set()
    last_year, last_month = None, None
    for i in range(1, len(tokens) - 2, 3):
        minguo, month_s, seg = tokens[i], tokens[i + 1], tokens[i + 2]
        month = int(month_s)
        if not 1 <= month <= 12:
            continue
        if minguo:
            year = int(minguo) + 1911
        elif last_year is not None:
            year = last_year + (1 if month < last_month else 0)
        else:
            year = ref.year
            if ref.month - month > 6:
                year += 1
            elif month - ref.month > 6:
                year -= 1
        last_year, last_month = year, month

        for a, b in re.findall(r"(\d{1,2})(?:\s*[-~～－–]\s*(\d{1,2}))?", seg):
            start = int(a)
            end = int(b) if b else start
            if start > end:
                start, end = end, start
            for day in range(start, end + 1):
                try:
                    out.add(datetime(year, month, day).strftime("%Y-%m-%d"))
                except ValueError:
                    pass
    return sorted(out)


def process_note(raw_note):
    """
    處理備註條件：
    - 如果備註中有「行駛」，就把「行駛」以及它前面的所有文字去掉。
    - 清理殘留的標點符號或空白。
    """
    if not raw_note:
        return ""

    note = raw_note.strip()

    if "行駛" in note:
        # 切割「行駛」字眼，取其右側的文字
        parts = note.split("行駛", 1)
        if len(parts) > 1:
            note = parts[1].strip()

    # 清理開頭或結尾殘留的句號、逗號、空格等
    cleaned = re.sub(r"^([。，、\s]+)", "", note).strip()
    return cleaned


def get_line_type(stops):
    """根據停靠站清單判斷經由線路"""
    station_names = [s.get("station", "") for s in stops]

    # 六家線（停靠六家站）
    if "六家" in station_names:
        return "六家線"

    # 內灣線（停靠內灣線上任一站，不含新竹、北新竹，且不停靠六家）
    neiwan_indicators = [
        "千甲",
        "新莊",
        "竹中",
        "上員",
        "榮華",
        "竹東",
        "橫山",
        "九讚頭",
        "合興",
        "富貴",
        "內灣",
    ]
    if any(stn in station_names for stn in neiwan_indicators) and "六家" not in station_names:
        return "內灣線"

    # 集集線（停靠集集線上任一站，不含二水）
    jiji_indicators = [
        "源泉",
        "濁水",
        "龍泉",
        "集集",
        "水里",
        "車埕",
    ]
    if any(stn in station_names for stn in jiji_indicators):
        return "集集線"

    # 沙崙線（停靠沙崙線上任一站，不含中洲）
    shalun_indicators = [
        "長榮大學",
        "沙崙",
    ]
    if any(stn in station_names for stn in shalun_indicators):
        return "沙崙線"

    # 平溪線與深澳線（不含三貂嶺、瑞芳；兩者皆停靠則標記為「經平溪線、深澳線」）
    pingxi_indicators = [
        "大華",
        "十分",
        "望古",
        "嶺腳",
        "平溪",
        "菁桐",
    ]
    shenao_indicators = [
        "海科館",
        "八斗子",
    ]
    has_pingxi = any(stn in station_names for stn in pingxi_indicators)
    has_shenao = any(stn in station_names for stn in shenao_indicators)

    if has_pingxi and has_shenao:
        return "經平溪線、深澳線"
    if has_pingxi:
        return "平溪線"
    if has_shenao:
        return "深澳線"

    # 海線指標站
    coast_indicators = [
        "追分",
        "大甲",
        "清水",
        "沙鹿",
        "龍井",
        "大肚",
        "後龍",
        "通霄",
        "苑裡",
    ]
    # 山線指標站
    mountain_indicators = [
        "苗栗",
        "豐原",
        "潭子",
        "臺中",
        "大慶",
        "成功",
        "三義",
        "銅鑼",
    ]
    has_coast = any(stn in station_names for stn in coast_indicators)
    has_mountain = any(stn in station_names for stn in mountain_indicators)

    # 同時停靠海線與山線站 → 成追線（經成功、追分之間的連絡線）
    # 竹南不能掉頭，故不會出現山線、海線交替的路線；專車已在前面排除
    if has_coast and has_mountain:
        return "成追線"
    if has_coast:
        return "海線"
    if has_mountain:
        return "山線"

    # 南迴線指標站（嚴格限縮為知本、加祿、內獅、枋山）
    nanhuai_indicators = ["知本", "加祿", "內獅", "枋山"]
    if any(stn in station_names for stn in nanhuai_indicators):
        return "南迴線"

    # 東部幹線指標站
    east_indicators = [
        "花蓮",
        "臺東",
        "宜蘭",
        "羅東",
        "蘇澳",
        "玉里",
        "關山",
        "池上",
        "瑞穗",
    ]
    if any(stn in station_names for stn in east_indicators):
        return "東部幹線"

    return "西部幹線"


def parse_train_data(data, date_str):
    """解析 API 回傳資料為加班車資訊（含車種、處理後備註、站點與線路）"""
    results = []
    for item in data.get("TrainTimetables", []):
        train_info = item.get("TrainInfo", {})
        train_no = train_info.get("TrainNo")

        if train_no and train_no.isdigit():
            train_num = int(train_no)
            raw_note = train_info.get("Note", "")
            note_str = (
                raw_note.get("Zh_tw", "")
                if isinstance(raw_note, dict)
                else str(raw_note or "")
            )

            train_type_dict = train_info.get("TrainTypeName", {})
            train_type = (
                train_type_dict.get("Zh_tw", "")
                if isinstance(train_type_dict, dict)
                else str(train_type_dict)
            )

            if (
                is_extra_train(train_type, note_str, train_num)
                and train_no not in EXCLUDE_TRAINS
            ):
                # 備註列出日期清單（如「11月19、21-22日及12月5-6日」）的車次：
                # 每天的時刻表可能都帶同一段備註，只保留備註列出的那幾天，
                # 避免整期 45 天都被標成加班。
                # （舊格式「12月5日」不受影響，維持原本行為）
                if not re.search(r"\d+月\d+日", note_str):
                    listed = parse_note_dates(note_str)
                    d = datetime.strptime(date_str, "%Y-%m-%d")
                    if listed and (d.month, d.day) not in listed:
                        continue

                # 增停、停駛同時存在（如支援減班的車次）→ 視為加班車(+)，以增停為優先
                if "增停" in note_str:
                    status_sign = "+"
                else:
                    status_sign = "-" if "停駛" in note_str else "+"

                processed_note = process_note(note_str)
                stop_times = item.get("StopTimes", [])

                start_station, end_station, start_time, end_time = (
                    "",
                    "",
                    "",
                    "",
                )
                stops = []

                if stop_times:
                    first_stop = stop_times[0]
                    last_stop = stop_times[-1]
                    s_name = first_stop.get("StationName", {})
                    start_station = (
                        s_name.get("Zh_tw", "")
                        if isinstance(s_name, dict)
                        else str(s_name)
                    )
                    start_time = first_stop.get("DepartureTime", "")[:5]

                    e_name = last_stop.get("StationName", {})
                    end_station = (
                        e_name.get("Zh_tw", "")
                        if isinstance(e_name, dict)
                        else str(e_name)
                    )
                    end_time = last_stop.get("ArrivalTime", "")[:5]

                    for st in stop_times:
                        st_name_dict = st.get("StationName", {})
                        st_name = (
                            st_name_dict.get("Zh_tw", "")
                            if isinstance(st_name_dict, dict)
                            else str(st_name_dict)
                        )
                        arr_time = st.get("ArrivalTime", "")[:5]
                        dep_time = st.get("DepartureTime", "")[:5]
                        stops.append({
                            "station": st_name,
                            "arrival": arr_time,
                            "departure": dep_time,
                        })

                line_type = get_line_type(stops)

                row = [None] * ROW_LEN
                row[IDX_TRAIN_NO] = train_no
                row[IDX_TRAIN_NUM] = train_num
                row[IDX_DATE] = date_str
                row[IDX_START_STN] = start_station
                row[IDX_START_TIME] = start_time
                row[IDX_END_STN] = end_station
                row[IDX_END_TIME] = end_time
                row[IDX_STATUS] = status_sign
                row[IDX_STOPS] = stops
                row[IDX_TYPE] = train_type
                row[IDX_NOTE] = processed_note
                row[IDX_LINE_TYPE] = line_type
                row[IDX_RUN_DATES] = parse_run_dates(note_str, date_str)  # 備註列出的全部行駛日
                row[IDX_RAW_NOTE] = note_str  # 原始完整備註（日期區間報告用）
                results.append(row)
    return results


# ==========================================
# 資料來源：官網車站查詢（找車）＋官網車次查詢（補停靠站）
# ==========================================
TIP_URL = "https://www.trc.com.tw/tra-tip-web/tip/tip001/tip112/"
FAILED_DAYS = []
QUERY_DELAY = 2.0    # 官網每次查詢間隔秒數
MAX_ATTEMPTS = 3

session = requests.Session()
session.headers["User-Agent"] = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")

day_cache = {}       # 輸出成 http_cache.json（格式同舊版，供 Cloudflare KV 使用）
found_trains = {}    # {"2027-02-03": {車次: 備註}}
# 要掃描的車站。發現漏車時，把該車會停的車站加進來
STATIONS = [
    "1000-臺北", "1040-樹林", "7360-瑞芳", "7190-宜蘭", "7000-花蓮", "6000-臺東",
    "1210-新竹", "1193-竹中", "1250-竹南", "2200-大甲", "3300-臺中", "3360-彰化",
    "3430-二水", "4080-嘉義", "4220-臺南", "4400-高雄", "5050-潮州",
]
detail_cache = {}    # {(車次, 備註): (車種, 停靠站)}，同班車只查一次
csrf_token = None


def http_get(url):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = session.get(url, timeout=30)
            r.raise_for_status()
            return r
        except Exception:
            if attempt == MAX_ATTEMPTS:
                raise
            time.sleep(5)


def query_station(date_str, station):
    """回傳 [(行駛日期, 車次, 備註), ...]，含順行和逆行"""
    global csrf_token
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            time.sleep(QUERY_DELAY)
            if not csrf_token:
                page = BeautifulSoup(http_get(TIP_URL + "gobystation").text, "html.parser")
                csrf_token = page.select_one('input[name="_csrf"]')["value"]
            r = session.post(TIP_URL + "querybystation", timeout=60, data={
                "_csrf": csrf_token,
                "rideDate": date_str.replace("-", "/"),
                "station": station})
            r.raise_for_status()
            return parse_station(r.text)
        except Exception as e:
            csrf_token = None
            print(f"[!] 查詢 {date_str} {station} 失敗（第 {attempt} 次）: {e}")
    raise RuntimeError(f"{station} 查詢失敗")


def parse_station(html):
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for block in soup.select("#clockwise div.body, #unclockwise div.body"):
        link = block.select_one('a[href*="querybytrainno"]')
        if not link:
            continue
        query = parse_qs(urlparse(link["href"]).query)
        lines = block.select("div.grid.pvs")
        note = lines[-1].find("span", recursive=False) if lines else None
        rows.append((query["rideDate"][0].replace("/", "-"),
                     query["trainNo"][0],
                     note.get_text(strip=True) if note else ""))
    if not rows:
        raise ValueError("頁面沒有任何班次（車站代碼錯誤、日期未開放或版面改了）")
    return rows


def scan_stations(start_date):
    # 多查一天：跨日車會出現在隔天的查詢結果，但連結帶的是原本的行駛日
    for i in range(DAYS_AHEAD + 1):
        date_str = (start_date + timedelta(days=i)).strftime("%Y-%m-%d")
        for station in STATIONS:
            try:
                for ride_date, train_no, note in query_station(date_str, station):
                    if (train_no.isdigit() and train_no not in EXCLUDE_TRAINS
                            and is_extra_train("", note, int(train_no))):
                        found_trains.setdefault(ride_date, {})[train_no] = note
            except Exception as e:
                print(f"[X] {date_str} {station}: {e}")
                FAILED_DAYS.append(f"{date_str} {station}")
                if len(FAILED_DAYS) >= 5:
                    raise RuntimeError("連續多次查詢失敗，中止掃描")
        print(f"[掃描] {date_str} 完成")


def parse_detail(html, train_no):
    soup = BeautifulSoup(html, "html.parser")
    name = soup.select_one("i.fa-train + span")
    train_type = re.sub(rf"\s*{train_no}$", "", name.get_text(strip=True)) if name else ""
    stops = []
    for row in soup.select("div.grid.pvs"):
        c = [d.get_text(strip=True)
             for d in row.find_all("div", class_="col", recursive=False)]
        if len(c) == 4:
            stops.append({"StationName": {"Zh_tw": c[0]},
                          "ArrivalTime": c[1], "DepartureTime": c[2]})
    return train_type, stops


def query_train(date_str, train_no):
    """官網車次查詢；查不到停靠站時丟出例外"""
    global csrf_token
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            time.sleep(QUERY_DELAY)
            if not csrf_token:
                page = BeautifulSoup(http_get(TIP_URL + "gobytrainno").text, "html.parser")
                csrf_token = page.select_one('input[name="_csrf"]')["value"]
            r = session.post(TIP_URL + "querybytrainno", timeout=20, data={
                "_csrf": csrf_token,
                "rideDate": date_str.replace("-", "/"),
                "trainNo": train_no})
            r.raise_for_status()
            train_type, stops = parse_detail(r.text, train_no)
            if stops:
                return train_type, stops
            raise ValueError("回應中沒有停靠站")
        except Exception as e:
            csrf_token = None
            print(f"[!] 查詢 {date_str} {train_no}次 失敗（第 {attempt} 次）: {e}")
    raise RuntimeError(f"{train_no}次 查詢失敗")


def fetch_single_day(date_obj):
    date_str = date_obj.strftime("%Y-%m-%d")
    try:
        timetables = []
        for train_no, note in found_trains.get(date_str, {}).items():
            cache_key = (train_no, note)
            if cache_key not in detail_cache:
                detail_cache[cache_key] = query_train(date_str, train_no)
            train_type, stops = detail_cache[cache_key]
            timetables.append({
                "TrainInfo": {"TrainNo": train_no, "Note": note,
                              "TrainTypeName": {"Zh_tw": train_type}},
                "StopTimes": stops})
        results = parse_train_data({"TrainTimetables": timetables}, date_str)
        day_cache[date_str] = {"last_modified": None, "results": results,
                               "tt_count": len(timetables)}
        print(f"[V] {date_str} 找到 {len(results)} 筆")
        return results
    except Exception as e:
        print(f"[X] {date_str} 抓取失敗: {e}")
        FAILED_DAYS.append(date_str)
        return []


def normalize_date_entry(entry, ref_dt):
    """把舊格式 'MM/DD+' 轉成 'YYYY-MM-DD+'（升級過渡用）；新格式原樣回傳。"""
    m = re.match(r"^(\d{2})/(\d{2})([+-]?)$", entry)
    if not m:
        return entry
    mon, day, sign = int(m.group(1)), m.group(2), m.group(3)
    year = ref_dt.year
    if ref_dt.month - mon > 6:      # 例如上次更新在 12 月、日期是 01 月 → 明年
        year += 1
    elif mon - ref_dt.month > 6:    # 例如上次更新在 1 月、日期是 12 月 → 去年
        year -= 1
    return f"{year}-{mon:02d}-{day}{sign}"


def fmt_date(entry):
    """'2026-12-20+' → '12/20+'，僅用於 Telegram 顯示。"""
    m = re.match(r"^\d{4}-(\d{2})-(\d{2})([+-]?)$", entry)
    return f"{m.group(1)}/{m.group(2)}{m.group(3)}" if m else entry


def fmt_dates(entries):
    return ", ".join(fmt_date(d) for d in sorted(entries))


def load_previous_trains():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[!] 讀取上一期 JSON 失敗: {e}")
            return {}
    return {}


def save_current_trains(train_dates, start_str=None, end_str=None):
    """儲存含線路、車種、過濾後備註與站點的 JSON"""
    tz_taipei = timezone(timedelta(hours=8))
    now_str = datetime.now(tz_taipei).strftime("%Y-%m-%d %H:%M:%S")

    serializable = {}
    for dir_key, trains in train_dates.items():
        serializable[dir_key] = {}
        for train_no, info in trains.items():
            all_dates = sorted(list(info["dates"]))
            dt_map = info.get("date_types", {})
            types = []
            for d in all_dates:
                t = dt_map.get(d[:10], info.get("type", ""))
                if t not in types:
                    types.append(t)
            if len(types) <= 1:
                serializable[dir_key][train_no] = {
                    "train_no": train_no,
                    "type": info.get("type", ""),
                    "note": info.get("note", ""),
                    "line_type": info.get("line_type", "西部幹線"),
                    "dates": all_dates,
                    "route": info["route"],
                    "stops": info.get("stops", []),
                    "date_types": dt_map,
                }
            else:
                # 同一車次不同車種 → 各自一筆（網頁顯示為兩張卡）
                for t in types:
                    serializable[dir_key][f"{train_no}|{t}"] = {
                        "train_no": train_no,
                        "type": t,
                        "note": info.get("type_notes", {}).get(t, info.get("note", "")),
                        "line_type": info.get("line_type", "西部幹線"),
                        "dates": [d for d in all_dates if dt_map.get(d[:10], info.get("type", "")) == t],
                        "route": info["route"],
                        "stops": info.get("stops", []),
                        "date_types": {k: v for k, v in dt_map.items() if v == t},
                    }

    output_data = {"last_updated": now_str, "data": serializable}
    if start_str and end_str:
        output_data["start_date"] = start_str
        output_data["end_date"] = end_str

    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(output_data, f, ensure_ascii=False, indent=2)
        print("[System] 成功儲存擴充狀態至 last_trains.json")
        return True
    except Exception as e:
        print(f"[!] 儲存 JSON 失敗: {e}")
        return False


def compare_new_trains(prev_data, current_train_dates):
    if not prev_data:
        return []

    prev_trains_data = prev_data.get("data", prev_data)
    new_items = []

    try:
        ref_dt = datetime.strptime(
            prev_data.get("last_updated", ""), "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        ref_dt = datetime.now(timezone(timedelta(hours=8)))

    for dir_key in ["shun", "ni"]:
        current_dict = current_train_dates.get(dir_key, {})
        prev_dict = {}
        for pk, pv in prev_trains_data.get(dir_key, {}).items():
            base = pk.split("|")[0]
            if base in prev_dict:
                prev_dict[base] = {**prev_dict[base], "dates": prev_dict[base].get("dates", []) + pv.get("dates", [])}
            else:
                prev_dict[base] = pv

        for train_no, curr_info in current_dict.items():
            curr_dates = curr_info["dates"]
            route = curr_info["route"]

            if train_no not in prev_dict:
                new_items.append(
                    f"*{train_no}次* ({route}) [全新車次]：{fmt_dates(curr_dates)}"
                )
            else:
                prev_dates = {
                    normalize_date_entry(d, ref_dt)
                    for d in prev_dict[train_no].get("dates", [])
                }
                added_dates = curr_dates - prev_dates
                if added_dates:
                    new_items.append(
                        f"*{train_no}次* ({route}) 新增日期：{fmt_dates(added_dates)}"
                    )

    return new_items


def send_telegram_messages(bot_token, chat_id, messages):
    if not bot_token:
        print("[TG Warning] 未設定 Telegram Bot Token，跳過。")
        return False

    if isinstance(chat_id, str):
        chat_ids = [
            c.strip()
            for c in chat_id.replace(";", ",").replace(" ", ",").split(",")
            if c.strip()
        ]
    elif isinstance(chat_id, list):
        chat_ids = chat_id
    else:
        chat_ids = [str(chat_id)] if chat_id else []

    if not chat_ids:
        print("[TG Warning] 未提供有效的 Chat ID，跳過。")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    any_chat_ok = False  # 至少有一個 Chat 完整收到所有訊息，就視為通知成功

    for target_id in chat_ids:
        print(f"[TG] 發送訊息至 Chat ID: {target_id}")
        chat_ok = True
        for msg in messages:
            payload = {
                "chat_id": target_id,
                "text": msg,
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
            }
            try:
                res = requests.post(url, json=payload, timeout=8)
                if res.status_code == 200:
                    print(f"[TG] 發送至 {target_id} 成功！")
                else:
                    chat_ok = False
                    print(f"[TG Error] 發送至 {target_id} 失敗: {res.text}")
            except Exception as e:
                chat_ok = False
                print(f"[TG Exception] 發送錯誤: {e}")
            time.sleep(0.3)
        any_chat_ok = any_chat_ok or chat_ok

    return any_chat_ok


def format_telegram_report(start_str, end_str, total_found, train_dates, new_items):
    messages = []
    header = ""
    if new_items:
        header += "相較前一報，異動了：\n"
        for item in new_items:
            header += f"• {item}\n"
        header += "------------------------------------\n\n"

    header += (
        f"臺鐵 45 天內加減班車彙整\n"
        f"統計區間：`{start_str}` ~ `{end_str}`\n"
        f"總計抓取：*{total_found}* 筆加班車紀錄\n"
        f"------------------------------------"
    )

    sections = [("順行（雙數車次）", "shun"), ("逆行（單數車次）", "ni")]
    current_msg = header + "\n\n"

    for title, dir_key in sections:
        data_dict = train_dates[dir_key]
        if not data_dict:
            continue

        current_msg += f"*{title}*\n"
        sorted_train_nos = sorted(data_dict.keys(), key=lambda x: int(x))

        for train_no in sorted_train_nos:
            info = data_dict[train_no]
            dates_str = fmt_dates(info["dates"])
            route = info["route"]
            
            line = f"• *{train_no}次* ({route})：{dates_str}\n"

            if len(current_msg) + len(line) > 3800:
                messages.append(current_msg)
                current_msg = f"*{title}（續）*\n" + line
            else:
                current_msg += line
        current_msg += "\n"

    if current_msg.strip():
        footer = "\n------------------------------------\n*詳細資訊請上：*\nhttps://tdx-extra-train-automatic-filtering.maichouyu.workers.dev/\n查看。"
        current_msg += footer
        messages.append(current_msg)

    return messages

def main():
    missing_vars = []
    if not TG_BOT_TOKEN:
        missing_vars.append("TG_BOT_TOKEN")
    if not TG_CHAT_ID:
        missing_vars.append("TG_CHAT_ID")

    if missing_vars:
        print(f"[Fatal Error] 缺少環境變數: {', '.join(missing_vars)}")
        sys.exit(1)

    tz_taipei = timezone(timedelta(hours=8))
    today_taipei = datetime.now(tz_taipei).date()
    end_date_taipei = today_taipei + timedelta(days=DAYS_AHEAD - 1)

    start_str = today_taipei.strftime("%Y-%m-%d")
    end_str = end_date_taipei.strftime("%Y-%m-%d")

    prev_data = load_previous_trains()

    train_dates = {"shun": {}, "ni": {}}
    total_found = 0

    print(f"開始抓取臺鐵 45 天加班車資料 ({start_str} ~ {end_str})...")

    try:
        scan_stations(today_taipei)
        for i in range(DAYS_AHEAD):
            day_results = fetch_single_day(today_taipei + timedelta(days=i))
            if day_results:
                for item in day_results:
                    # 舊快取的每筆資料只有前 12 欄（沒有備註行駛日、原始備註）
                    run_dates = item[IDX_RUN_DATES] if len(item) > IDX_RUN_DATES else []
                    raw_note = item[IDX_RAW_NOTE] if len(item) > IDX_RAW_NOTE else ""
                    train_no = item[IDX_TRAIN_NO]
                    train_num = item[IDX_TRAIN_NUM]
                    date_str = item[IDX_DATE]
                    start_station = item[IDX_START_STN]
                    start_time = item[IDX_START_TIME]
                    end_station = item[IDX_END_STN]
                    end_time = item[IDX_END_TIME]
                    status_sign = item[IDX_STATUS]
                    stops = item[IDX_STOPS]
                    train_type = item[IDX_TYPE]
                    note = item[IDX_NOTE]
                    line_type = item[IDX_LINE_TYPE]
                    total_found += 1
                    dir_key = "shun" if train_num % 2 == 0 else "ni"

                    if train_no not in train_dates[dir_key]:
                        start_part = (
                            f"{start_station} {start_time}"
                            if start_time
                            else start_station
                        )
                        end_part = (
                            f"{end_station} {end_time}"
                            if end_time
                            else end_station
                        )
                        route_str = (
                            f"{start_part} -> {end_part}"
                            if start_station and end_station
                            else "未知區間"
                        )

                        train_dates[dir_key][train_no] = {
                            "type": train_type,
                            "note": note,
                            "line_type": line_type,
                            "dates": set(),
                            "route": route_str,
                            "stops": stops,
                            "raw_note": raw_note,
                        }

                    date_entry = f"{date_str}{status_sign}"
                    train_dates[dir_key][train_no]["dates"].add(date_entry)

                    # 同一車次在不同日期車種可能不同（例如 5145：11/27 為 3000、12/24 為推拉式）
                    # 不同車種全部列出，用「 / 」串接，依首次出現順序
                    cur = train_dates[dir_key][train_no]
                    types_list = cur.setdefault("types", [])
                    if train_type and train_type not in types_list:
                        types_list.append(train_type)
                        cur["type"] = " / ".join(types_list)

                    # 每種車種各自的備註（不同車種的備註可能不同，例如無座票只適用於 3000）
                    tn = cur.setdefault("type_notes", {})
                    if train_type and train_type not in tn:
                        tn[train_type] = note

                    # 每個日期各自的車種（TDX 當天的日期，以及備註補齊的行駛日）
                    dt_map = cur.setdefault("date_types", {})
                    dt_map.setdefault(date_str, train_type)
                    for rd in run_dates:
                        if start_str <= rd <= end_str:
                            dt_map.setdefault(rd, train_type)

                    # 以備註列出的行駛日補齊 TDX 缺漏的日期（取聯集，只保留統計範圍內）
                    for rd in run_dates:
                        if start_str <= rd <= end_str:
                            train_dates[dir_key][train_no]["dates"].add(f"{rd}{status_sign}")

        # 防呆：API 異常回傳空資料時，不覆蓋舊狀態（否則下次全部變「全新車次」）
        prev_has_trains = any(
            prev_data.get("data", prev_data).get(k) for k in ("shun", "ni")
        ) if prev_data else False
        if FAILED_DAYS:
            print(f"[Fatal Error] 以下日期抓取失敗：{', '.join(sorted(FAILED_DAYS))}，本次不更新狀態。")
            sys.exit(1)

        if total_found == 0 and prev_has_trains:
            print("[Fatal Error] 本次抓到 0 筆資料但上一期有資料，疑似 API 異常，保留舊狀態不覆蓋。")
            sys.exit(1)

        with open("http_cache.json", "w", encoding="utf-8") as f:
            json.dump(day_cache, f, ensure_ascii=False, indent=2)
        new_items = compare_new_trains(prev_data, train_dates)

        print("\n[System] 資料比對完成，準備發送 TG 訊息...")
        tg_messages = format_telegram_report(
            start_str, end_str, total_found, train_dates, new_items
        )
        tg_ok = send_telegram_messages(TG_BOT_TOKEN, TG_CHAT_ID, tg_messages)

        # 通知成功後才更新狀態；否則下次執行仍會與「上次已通知的版本」比對
        if tg_ok:
            save_current_trains(train_dates, start_str, end_str)
        else:
            print("[Fatal Error] Telegram 通知失敗，未更新 last_trains.json，下次會重新比對。")
            sys.exit(1)

    except Exception as e:
        print(f"[Fatal Error] 執行過程發生錯誤: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
