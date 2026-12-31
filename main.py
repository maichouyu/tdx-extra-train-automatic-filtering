"""臺鐵官網資料來源（每天 12:00 執行）。比對、通知、存檔沿用 main.py。"""
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

import main as core

TIP_URL = "https://www.trc.com.tw/tra-tip-web/tip/tip001/tip112/"
QUERY_DELAY = 2.0    # 官網每次查詢間隔秒數
MAX_ATTEMPTS = 3
# 要掃描的車站（23 站折衷版）。發現漏車時，把該車會停的車站加進來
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
]

session = requests.Session()
session.headers["User-Agent"] = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")
csrf_token = None


def classify_type(train_type, note):
    """備註寫「柴聯自強號」→ 柴聯自強；其他一般自強 → 推拉式。
    3000 型、普悠瑪、太魯閣、莒光等其他車種維持官網寫法。"""
    if "柴聯自強" in note:
        return "柴聯自強"
    if "自強" in train_type and not any(
            k in train_type for k in ("3000", "新自強", "普悠瑪", "太魯閣")):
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
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            time.sleep(QUERY_DELAY)
            if not csrf_token:
                page = BeautifulSoup(http_get(TIP_URL + page_name).text, "html.parser")
                csrf_token = page.select_one('input[name="_csrf"]')["value"]
            r = session.post(TIP_URL + action, timeout=60, data={"_csrf": csrf_token, **data})
            r.raise_for_status()
            return parse(r.text)
        except Exception as e:
            csrf_token = None
            print(f"[!] 查詢 {label} 失敗（第 {attempt} 次）: {e}")
    raise RuntimeError(f"{label} 查詢失敗")


def parse_station(html):
    """回傳 [(行駛日期, 車次, 備註), ...]，含順行和逆行"""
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


def parse_detail(html, train_no):
    """回傳 (車種, 停靠站清單)"""
    soup = BeautifulSoup(html, "html.parser")
    name = soup.select_one("i.fa-train + span")
    train_type = ""
    if name:
        train_type = name.get_text(strip=True).removesuffix(train_no).strip()
    stops = []
    for row in soup.select("div.grid.pvs"):
        c = [d.get_text(strip=True)
             for d in row.find_all("div", class_="col", recursive=False)]
        if len(c) == 4:
            stops.append({"StationName": {"Zh_tw": c[0]},
                          "ArrivalTime": c[1], "DepartureTime": c[2]})
    if not stops:
        raise ValueError("回應中沒有停靠站")
    return train_type, stops


def scan_stations(start_date):
    """回傳 {行駛日: {車次: 備註}}"""
    found, failed = {}, []
    # 多查一天：跨日車會出現在隔天的查詢結果，但連結帶的是原本的行駛日
    for i in range(core.DAYS_AHEAD + 1):
        date_str = (start_date + timedelta(days=i)).strftime("%Y-%m-%d")
        for station in STATIONS:
            try:
                for ride_date, train_no, note in post_query(
                        "gobystation", "querybystation",
                        {"rideDate": date_str.replace("-", "/"), "station": station},
                        parse_station, f"{date_str} {station}"):
                    if (train_no.isdigit() and train_no not in core.EXCLUDE_TRAINS
                            and core.is_extra_train("", note, int(train_no))):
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
            "gobytrainno", "querybytrainno",
            {"rideDate": date_str.replace("-", "/"), "trainNo": train_no},
            lambda html: parse_detail(html, train_no), f"{date_str} {train_no}次")
        timetables.append({
            "TrainInfo": {"TrainNo": train_no, "Note": note,
                          "TrainTypeName": {"Zh_tw": classify_type(train_type, note)}},
            "StopTimes": stops})
    return core.parse_train_data({"TrainTimetables": timetables}, date_str)


def run():
    if not core.TG_BOT_TOKEN or not core.TG_CHAT_ID:
        print("[Fatal Error] 缺少 TG_BOT_TOKEN 或 TG_CHAT_ID")
        sys.exit(1)

    today = datetime.now(timezone(timedelta(hours=8))).date()
    try:
        found = scan_stations(today)
        rows = []
        for i in range(core.DAYS_AHEAD):
            date_str = (today + timedelta(days=i)).strftime("%Y-%m-%d")
            day = fetch_day(date_str, found.get(date_str, {}))
            print(f"[V] {date_str} 找到 {len(day)} 筆")
            rows.extend(day)
        core.save_source(core.TRA_ROWS_FILE, rows)
        core.publish()
    except Exception as e:
        print(f"[Fatal Error] 執行過程發生錯誤: {e}")
        sys.exit(1)


if __name__ == "__main__":
    run()
