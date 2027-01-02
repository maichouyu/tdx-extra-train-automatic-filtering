"""臺鐵官網 45 天內加減班車監測（單檔獨立執行版：23 站爬蟲 + 比對 + Telegram 通知 + 存檔 + HTTP Cache 輸出）。"""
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
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# ==========================================
# 從 GitHub Secrets 讀取設定（支援多 Chat ID）
# ==========================================
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN")

tg_ids = []
if os.environ.get("TG_CHAT_ID"):
    tg_ids.append(os.environ.get("TG_CHAT_ID").strip())
if os.environ.get("TG_CHAT_ID_2"):
    tg_ids.append(os.environ.get("TG_CHAT_ID_2").strip())

TG_CHAT_ID = ",".join(tg_ids) if tg_ids else None

DAYS_AHEAD = 45  # 統計天數設定為 45 天
EXCLUDE_TRAINS = []
STATE_FILE = "last_trains.json"
CACHE_FILE = "http_cache.json"  # 供上傳 Cloudflare KV 與備份使用

# 每筆車次資料（list）各位置的意義：讀、寫都用這些名字，不要直接寫數字
(
    IDX_TRAIN_NO, IDX_TRAIN_NUM, IDX_DATE, IDX_START_STN, IDX_START_TIME,
    IDX_END_STN, IDX_END_TIME, IDX_STATUS, IDX_STOPS, IDX_TYPE, IDX_NOTE,
    IDX_LINE_TYPE, IDX_RUN_DATES, IDX_RAW_NOTE,
) = range(14)
ROW_LEN = 14

# ==========================================
# 臺鐵官網爬蟲設定
# ==========================================
TIP_URL = "https://www.trc.com.tw/tra-tip-web/tip/tip001/tip112/"
QUERY_DELAY = 2.0    # 官網每次查詢間隔秒數
MAX_ATTEMPTS = 4
RETRY_WAITS = [30, 180, 600]  # 第 1、2、3 次失敗後等幾秒（官網擋人時要休息久一點）

# 要掃描的車站（24 站）。發現漏車時，把該車會停的車站加進來
STATIONS = [
    # 縱貫線北段・宜蘭線・北迴線・臺東線
    "0900-基隆", "1000-臺北", "1040-樹林", "7360-瑞芳", "7190-宜蘭",
    "7120-蘇澳", "7000-花蓮", "6110-玉里", "6000-臺東",

    # 竹苗・海線・山線
    "1210-新竹", "1193-竹中", "1250-竹南", "2200-大甲", "2230-沙鹿",
    "3300-臺中", "3360-彰化", "3430-二水",

    # 縱貫線南段・屏東線・南迴線端點
    "4080-嘉義", "4220-臺南", "4270-中洲", "4400-高雄", "5050-潮州",
    "5120-枋寮",

    # 平溪線（天燈節等臨時加開的十分↔菁桐區間車不經瑞芳）
    "7332-十分",
]

session = requests.Session()
session.headers["User-Agent"] = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
)
csrf_token = None


# ==========================================
# 判斷與解析函式
# ==========================================
def is_special_train(train_type, note):
    """專車、專開一律不抓（車種或備註出現皆排除）"""
    return any(k in train_type or k in note for k in ("專車", "專開"))


def parse_note_dates(text):
    """
    解析「月 + 日期清單」的寫法，回傳 {(月, 日), ...}。
    支援：11月 14-15、21-22、28-29日及12月5-6、12-13日(共10天)
    """
    result = set()
    parts = re.split(r"(\d{1,2})\s*月", text)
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


def has_change_note(note, date_str):
    """
    備註有「增停」或「截短」，且適用於這一天。
    只看提到增停／截短的那一句：句中有列日期就要符合當天；
    沒列日期，或寫「X日起」「X日至Y日」的，一律算符合。
    """
    d = datetime.strptime(date_str, "%Y-%m-%d")
    for sentence in re.split(r"[。※；;]", note):
        if "增停" not in sentence and "截短" not in sentence:
            continue
        if re.search(r"日\s*(?:\([^)]*\))?\s*(?:起|至\s*\d)", sentence):
            return True
        listed = parse_note_dates(sentence)
        if not listed or (d.month, d.day) in listed:
            return True
    return False


def parse_run_dates(raw_note, ref_date_str):
    """
    備註「行駛」前面若是純日期清單，就解析成完整的 ISO 日期清單。
    只在「行駛」前面全是日期寫法時才展開。
    """
    if not raw_note or "行駛" not in raw_note:
        return []
    head = raw_note.split("行駛", 1)[0].strip()
    probe = re.sub(r"民國\s*\d+\s*年", "", head)
    if "月" not in probe or not re.fullmatch(r"[\s\d月日、,，及和\-~～－–]+", probe):
        return []

    try:
        ref = datetime.strptime(ref_date_str, "%Y-%m-%d")
    except ValueError:
        return []

    tokens = re.split(r"(?:民國\s*(\d+)\s*年\s*)?(\d{1,2})\s*月", head)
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
    """去掉備註中「行駛」及其前面的文字，並清理開頭標點與空白。"""
    if not raw_note:
        return ""
    note = raw_note.strip()
    if "行駛" in note:
        parts = note.split("行駛", 1)
        if len(parts) > 1:
            note = parts[1].strip()
    return re.sub(r"^([。，、\s]+)", "", note).strip()


def get_line_type(stops):
    """根據停靠站清單判斷經由線路"""
    station_names = [s.get("station", "") for s in stops]

    if "六家" in station_names:
        return "六家線"

    neiwan_indicators = [
        "千甲", "新莊", "竹中", "上員", "榮華", "竹東",
        "橫山", "九讚頭", "合興", "富貴", "內灣",
    ]
    if any(stn in station_names for stn in neiwan_indicators) and "六家" not in station_names:
        return "內灣線"

    jiji_indicators = ["源泉", "濁水", "龍泉", "集集", "水里", "車埕"]
    if any(stn in station_names for stn in jiji_indicators):
        return "集集線"

    shalun_indicators = ["長榮大學", "沙崙"]
    if any(stn in station_names for stn in shalun_indicators):
        return "沙崙線"

    pingxi_indicators = ["大華", "十分", "望古", "嶺腳", "平溪", "菁桐"]
    shenao_indicators = ["海科館", "八斗子"]
    has_pingxi = any(stn in station_names for stn in pingxi_indicators)
    has_shenao = any(stn in station_names for stn in shenao_indicators)

    if has_pingxi and has_shenao:
        return "經平溪線、深澳線"
    if has_pingxi:
        return "平溪線"
    if has_shenao:
        return "深澳線"

    coast_indicators = [
        "追分", "大甲", "清水", "沙鹿", "龍井", "大肚", "後龍", "通霄", "苑裡",
    ]
    mountain_indicators = [
        "苗栗", "豐原", "潭子", "臺中", "大慶", "成功", "三義", "銅鑼",
    ]
    has_coast = any(stn in station_names for stn in coast_indicators)
    has_mountain = any(stn in station_names for stn in mountain_indicators)

    if has_coast and has_mountain:
        return "成追線"
    if has_coast:
        return "海線"
    if has_mountain:
        return "山線"

    nanhuai_indicators = ["知本", "加祿", "內獅", "枋山"]
    if any(stn in station_names for stn in nanhuai_indicators):
        return "南迴線"

    east_indicators = [
        "花蓮", "臺東", "宜蘭", "羅東", "蘇澳", "玉里", "關山", "池上", "瑞穗",
    ]
    if any(stn in station_names for stn in east_indicators):
        return "東部幹線"

    return "西部幹線"


def parse_train_data(data, date_str):
    """解析整理後的車次資料為加班車清單（含車種、處理後備註、站點與線路）"""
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
                not is_special_train(train_type, note_str)
                and train_no not in EXCLUDE_TRAINS
            ):
                if "增停" in note_str or "截短" in note_str:
                    status_sign = "+"
                else:
                    status_sign = "-" if "停駛" in note_str else "+"

                processed_note = process_note(note_str)
                stop_times = item.get("StopTimes", [])

                start_station, end_station, start_time, end_time = "", "", "", ""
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
                        stops.append({
                            "station": st_name,
                            "arrival": st.get("ArrivalTime", "")[:5],
                            "departure": st.get("DepartureTime", "")[:5],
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
                # 增停／截短只適用特定日期，不依備註展開其他行駛日
                row[IDX_RUN_DATES] = (
                    [] if "增停" in note_str or "截短" in note_str
                    else parse_run_dates(note_str, date_str)
                )
                row[IDX_RAW_NOTE] = note_str
                results.append(row)
    return results


# ==========================================
# 狀態存取、比對與 Telegram 通知函式
# ==========================================
def save_http_cache(cache_data):
    """儲存 HTTP 快取至檔案，供 Cloudflare KV 上傳使用。
    保留舊快取中的過去日期，本次有抓的日期以新資料覆蓋。"""
    history = {}
    if os.path.exists(CACHE_FILE):
        # 舊檔讀不了就讓程式中止，避免把歷史紀錄蓋掉
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            history = json.load(f)
    history.update(cache_data)
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(history.items())), f, ensure_ascii=False, indent=2)
        print(f"[System] 已儲存 {CACHE_FILE}（累積 {len(history)} 天），準備上傳 Cloudflare KV")
    except Exception as e:
        print(f"[!] 儲存 {CACHE_FILE} 失敗: {e}")


def normalize_date_entry(entry, ref_dt):
    """把舊格式 'MM/DD+' 轉成 'YYYY-MM-DD+'（升級過渡用）；新格式原樣回傳。"""
    m = re.match(r"^(\d{2})/(\d{2})([+-]?)$", entry)
    if not m:
        return entry
    mon, day, sign = int(m.group(1)), m.group(2), m.group(3)
    year = ref_dt.year
    if ref_dt.month - mon > 6:
        year += 1
    elif mon - ref_dt.month > 6:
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


def build_notes(all_notes, dates):
    """依日期把備註分組：相同敘述合併，日期近的排前面。"""
    groups = {}
    for d in sorted({x[:10] for x in dates}):
        note = all_notes.get(d, "")
        # 只差在空白的視為同一種敘述
        g = groups.setdefault(re.sub(r"\s+", "", note), {"note": note, "dates": []})
        g["dates"].append(d)
    return list(groups.values())


def build_timetables(all_times, dates):
    """依日期把時刻表分組：起訖與停靠時刻完全相同的合併，日期近的排前面。"""
    groups = {}
    for d in sorted({x[:10] for x in dates}):
        tt = all_times.get(d)
        if not tt:
            continue
        key = json.dumps([tt["route"], tt["stops"]], ensure_ascii=False, sort_keys=True)
        groups.setdefault(key, {**tt, "dates": []})["dates"].append(d)
    return list(groups.values())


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

            # 當天實際查到的備註，優先於從其他日期備註展開的
            all_notes = {**info.get("run_notes", {}), **info.get("date_notes", {})}
            for key, entry in serializable[dir_key].items():
                if key.split("|")[0] != train_no:
                    continue
                notes = build_notes(all_notes, entry["dates"])
                if notes:
                    entry["note"] = notes[0]["note"]
                if len(notes) > 1:
                    entry["notes"] = notes

                all_times = {**info.get("run_times", {}), **info.get("date_times", {})}
                timetables = build_timetables(all_times, entry["dates"])
                if timetables:
                    entry["route"] = timetables[0]["route"]
                    entry["stops"] = timetables[0]["stops"]
                if len(timetables) > 1:
                    entry["timetables"] = timetables

    output_data = {"last_updated": now_str, "data": serializable}
    if start_str and end_str:
        output_data["start_date"] = start_str
        output_data["end_date"] = end_str

    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(output_data, f, ensure_ascii=False, indent=2)
        print(f"[System] 成功儲存擴充狀態至 {STATE_FILE}")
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
                prev_dict[base] = {
                    **prev_dict[base],
                    "dates": prev_dict[base].get("dates", []) + pv.get("dates", []),
                }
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
    any_chat_ok = False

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
            # 起訖時間不同的日期分行列出
            all_times = {**info.get("run_times", {}), **info.get("date_times", {})}
            by_route = {}
            for d in sorted(info["dates"]):
                route = all_times.get(d[:10], {}).get("route", info["route"])
                by_route.setdefault(route, []).append(d)

            line = "".join(
                f"• *{train_no}次* ({route})：{fmt_dates(ds)}\n"
                for route, ds in by_route.items()
            )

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


# ==========================================
# 臺鐵官網爬取函式
# ==========================================
def classify_type(train_type, note):
    """備註寫「柴聯自強號」→ 柴聯自強；其他一般自強 → 推拉式。
    3000 型、普悠瑪、太魯閣、莒光等其他車種維持官網寫法。"""
    if "柴聯自強" in note:
        return "柴聯自強"
    if "自強" in train_type and not any(
        k in train_type for k in ("3000", "新自強", "普悠瑪", "太魯閣")
    ):
        return "自強(推拉式)"
    return train_type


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


def post_query(page_name, action, data, parse, label):
    """取得 CSRF token 後送出查詢；失敗自動重試"""
    global csrf_token
    no_form = 0  # 查詢頁沒有查詢表單的次數
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            time.sleep(QUERY_DELAY)
            if not csrf_token:
                res = http_get(TIP_URL + page_name)
                page = BeautifulSoup(res.text, "html.parser")
                tag = page.select_one('input[name="_csrf"]')
                if not tag:
                    # 印出官網實際回了什麼，方便判斷是被擋還是維護中
                    text = " ".join(page.get_text(" ").split())[:150]
                    no_form += 1
                    if no_form >= 2:
                        # 官網切成精簡版時重試沒用，直接結束（SystemExit 不會被下面的 except 接住）
                        print(f"[Fatal Error] 連續兩次拿不到查詢表單（HTTP {res.status_code}）：{text}")
                        print("[Fatal Error] 保留舊資料，等下一次排程再執行")
                        sys.exit(1)
                    raise RuntimeError(f"查詢頁異常（HTTP {res.status_code}）：{text}")
                csrf_token = tag["value"]
            r = session.post(TIP_URL + action, timeout=60, data={"_csrf": csrf_token, **data})
            r.raise_for_status()
            return parse(r.text)
        except Exception as e:
            csrf_token = None
            print(f"[!] 查詢 {label} 失敗（第 {attempt} 次）: {e}")
            if attempt < MAX_ATTEMPTS:
                wait = RETRY_WAITS[attempt - 1]
                print(f"[等待] {wait} 秒後換新連線重試")
                session.cookies.clear()
                session.close()
                time.sleep(wait)
    raise RuntimeError(f"{label} 查詢失敗")


def parse_station(html):
    """回傳 [(行駛日期, 車次, 備註, 是否有加班列車圖示), ...]，含順行和逆行"""
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for block in soup.select("#clockwise div.body, #unclockwise div.body"):
        link = block.select_one('a[href*="querybytrainno"]')
        if not link:
            continue
        query = parse_qs(urlparse(link["href"]).query)
        lines = block.select("div.grid.pvs")
        note = lines[-1].find("span", recursive=False) if lines else None
        rows.append((
            query["rideDate"][0].replace("/", "-"),
            query["trainNo"][0],
            note.get_text(strip=True) if note else "",
            block.select_one('img[src*="serve-overtime"]') is not None,
        ))
    if not rows:
        raise ValueError("頁面沒有任何班次（車站代碼錯誤、日期未開放或版面改了）")
    return rows


def parse_detail(html, train_no):
    """回傳 (車種, 停靠站清單)"""
    soup = BeautifulSoup(html, "html.parser")
    name = soup.select_one("i.fa-train + span")
    train_type = ""
    if name:
        train_type = name.get_text(strip=True).removesuffix(train_no).strip()
    stops = []
    for row in soup.select("div.grid.pvs"):
        c = [
            d.get_text(strip=True)
            for d in row.find_all("div", class_="col", recursive=False)
        ]
        if len(c) == 4:
            stops.append({
                "StationName": {"Zh_tw": c[0]},
                "ArrivalTime": c[1],
                "DepartureTime": c[2],
            })
    if not stops:
        raise ValueError("回應中沒有停靠站")
    return train_type, stops


def scan_stations(start_date):
    """回傳 {行駛日: {車次: 備註}}"""
    found, failed = {}, []
    # 多查一天：跨日車會出現在隔天的查詢結果，但連結帶的是原本的行駛日
    for i in range(DAYS_AHEAD + 1):
        date_str = (start_date + timedelta(days=i)).strftime("%Y-%m-%d")
        for station in STATIONS:
            try:
                for ride_date, train_no, note, has_icon in post_query(
                    "gobystation",
                    "querybystation",
                    {"rideDate": date_str.replace("-", "/"), "station": station},
                    parse_station,
                    f"{date_str} {station}",
                ):
                    # 有「加班列車」圖示，或備註當天有增停／截短，任一成立就抓
                    if (
                        (has_icon or has_change_note(note, ride_date))
                        and train_no.isdigit()
                        and train_no not in EXCLUDE_TRAINS
                        and not is_special_train("", note)
                    ):
                        found.setdefault(ride_date, {})[train_no] = note
            except Exception as e:
                print(f"[X] {e}")
                failed.append(f"{date_str} {station}")
                if len(failed) >= 5:
                    raise RuntimeError("多次查詢失敗，中止掃描")
        print(f"[掃描] {date_str} 完成")
    if failed:
        raise RuntimeError(f"查詢失敗：{', '.join(failed)}")
    return found


def fetch_day(date_str, trains):
    timetables = []
    for train_no, note in trains.items():
        # 每個日期各自查詢：同一車次不同日期的車種、停靠站可能不同
        train_type, stops = post_query(
            "gobytrainno",
            "querybytrainno",
            {"rideDate": date_str.replace("-", "/"), "trainNo": train_no},
            lambda html, tno=train_no: parse_detail(html, tno),
            f"{date_str} {train_no}次",
        )
        timetables.append({
            "TrainInfo": {
                "TrainNo": train_no,
                "Note": note,
                "TrainTypeName": {"Zh_tw": classify_type(train_type, note)},
            },
            "StopTimes": stops,
        })
    return parse_train_data({"TrainTimetables": timetables}, date_str)


def run():
    missing_vars = []
    if not TG_BOT_TOKEN:
        missing_vars.append("TG_BOT_TOKEN")
    if not TG_CHAT_ID:
        missing_vars.append("TG_CHAT_ID")
    if missing_vars:
        print(f"[Fatal Error] 缺少環境變數: {', '.join(missing_vars)}")
        sys.exit(1)

    tz_taipei = timezone(timedelta(hours=8))
    today = datetime.now(tz_taipei).date()
    end_date = today + timedelta(days=DAYS_AHEAD - 1)
    start_str = today.strftime("%Y-%m-%d")
    end_str = end_date.strftime("%Y-%m-%d")

    prev_data = load_previous_trains()
    train_dates = {"shun": {}, "ni": {}}
    http_cache = {}
    total_found = 0

    print(f"開始從臺鐵官網抓取 {DAYS_AHEAD} 天加班車資料 ({start_str} ~ {end_str})...")

    try:
        found = scan_stations(today)
        for i in range(DAYS_AHEAD):
            date_str = (today + timedelta(days=i)).strftime("%Y-%m-%d")
            day_results = fetch_day(date_str, found.get(date_str, {}))
            print(f"[V] {date_str} 找到 {len(day_results)} 筆")

            http_cache[date_str] = {
                "last_modified": None,
                "results": day_results,
                "tt_count": len(day_results),
            }

            for item in day_results:
                run_dates = item[IDX_RUN_DATES] if len(item) > IDX_RUN_DATES else []
                raw_note = item[IDX_RAW_NOTE] if len(item) > IDX_RAW_NOTE else ""
                train_no = item[IDX_TRAIN_NO]
                train_num = item[IDX_TRAIN_NUM]
                item_date_str = item[IDX_DATE]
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

                start_part = f"{start_station} {start_time}" if start_time else start_station
                end_part = f"{end_station} {end_time}" if end_time else end_station
                route_str = (
                    f"{start_part} -> {end_part}"
                    if start_station and end_station
                    else "未知區間"
                )

                if train_no not in train_dates[dir_key]:
                    train_dates[dir_key][train_no] = {
                        "type": train_type,
                        "note": note,
                        "line_type": line_type,
                        "dates": set(),
                        "route": route_str,
                        "stops": stops,
                        "raw_note": raw_note,
                    }

                cur = train_dates[dir_key][train_no]
                cur["dates"].add(f"{item_date_str}{status_sign}")

                types_list = cur.setdefault("types", [])
                if train_type and train_type not in types_list:
                    types_list.append(train_type)
                    cur["type"] = " / ".join(types_list)

                cur.setdefault("date_notes", {})[item_date_str] = note
                timetable = {"route": route_str, "stops": stops}
                cur.setdefault("date_times", {})[item_date_str] = timetable

                dt_map = cur.setdefault("date_types", {})
                dt_map.setdefault(item_date_str, train_type)
                for rd in run_dates:
                    if start_str <= rd <= end_str:
                        dt_map.setdefault(rd, train_type)
                        cur.setdefault("run_notes", {}).setdefault(rd, note)
                        cur.setdefault("run_times", {}).setdefault(rd, timetable)
                        cur["dates"].add(f"{rd}{status_sign}")

        prev_has_trains = (
            any(prev_data.get("data", prev_data).get(k) for k in ("shun", "ni"))
            if prev_data
            else False
        )
        if total_found == 0 and prev_has_trains:
            print("[Fatal Error] 本次抓到 0 筆資料但上一期有資料，疑似網站異常，保留舊狀態不覆蓋。")
            sys.exit(1)

        save_http_cache(http_cache)
        new_items = compare_new_trains(prev_data, train_dates)

        print("\n[System] 資料比對完成，準備發送 TG 訊息...")
        tg_messages = format_telegram_report(
            start_str, end_str, total_found, train_dates, new_items
        )
        tg_ok = send_telegram_messages(TG_BOT_TOKEN, TG_CHAT_ID, tg_messages)

        if tg_ok:
            save_current_trains(train_dates, start_str, end_str)
        else:
            print("[Fatal Error] Telegram 通知失敗，未更新 last_trains.json，下次會重新比對。")
            sys.exit(1)

    except Exception as e:
        print(f"[Fatal Error] 執行過程發生錯誤: {e}")
        sys.exit(1)


if __name__ == "__main__":
    run()
