# -*- coding: utf-8 -*-
"""
OSM-Free-Task.py
เวอร์ชันฟรี ไม่ต้องใช้ Google Cloud / ไม่ต้องล็อกอิน / ไม่มีค่าใช้จ่าย

ดึงข้อมูลจุด (nodes) จาก OpenStreetMap ตรงจาก Overpass API
แล้วสร้างแผนที่ Interactive Map (folium + MarkerCluster) บันทึกเป็นไฟล์ HTML
ผลลัพธ์เหมือนกับ BigQuery-Task.py แต่ไม่ต้องตั้งค่า credentials ใด ๆ
"""

import webbrowser
from pathlib import Path

import folium
import requests
from folium.plugins import MarkerCluster

# ============================================================
# ตัวแปรตั้งค่า (แก้ไขได้ตามต้องการ)
# ============================================================
PROVINCE = "Bangkok"        # ชื่อจังหวัด (ภาษาอังกฤษ) ที่ใช้เป็นขอบเขตค้นหา
DISTRICT = None             # อำเภอ/เขต สำหรับกรองเพิ่ม (None = ไม่กรอง)
SUBDISTRICT = None          # ตำบล/แขวง สำหรับกรองเพิ่ม (None = ไม่กรอง)
MAX_RECORDS = 5000          # จำนวนจุดสูงสุดที่แสดง
OUTPUT_HTML = "osm_interactive_map.html"

OVERPASS_URL = "https://overpass-api.de/api/interpreter"

# Tag ที่อาจใช้แทนข้อมูลเขตการปกครองแต่ละระดับ
PROVINCE_KEYS = ["addr:province", "addr:state"]
DISTRICT_KEYS = ["addr:district", "addr:county", "addr:city"]
SUBDISTRICT_KEYS = ["addr:subdistrict", "addr:suburb", "addr:village"]


def first_tag(tags: dict, keys: list[str]) -> str | None:
    """คืนค่าแรกที่เจอจากรายการ tag ที่กำหนด"""
    for k in keys:
        if tags.get(k):
            return tags[k]
    return None


def build_query() -> str:
    """สร้าง Overpass QL: หา node ที่มีข้อมูลที่อยู่ ภายในขอบเขตจังหวัด"""
    return f"""
    [out:json][timeout:180];
    area["boundary"="administrative"]["name:en"="{PROVINCE}"]->.a;
    (
      node(area.a)["addr:subdistrict"];
      node(area.a)["addr:district"];
      node(area.a)["addr:suburb"];
    );
    out body {MAX_RECORDS};
    """


def fetch_data() -> list[dict]:
    """เรียก Overpass API แล้วคืนรายการจุดที่ผ่านการกรอง"""
    print("กำลังดึงข้อมูลจาก Overpass API ...")
    resp = requests.post(OVERPASS_URL, data={"data": build_query()}, timeout=300)
    resp.raise_for_status()
    elements = resp.json().get("elements", [])

    rows = []
    for el in elements:
        if el.get("type") != "node":
            continue
        tags = el.get("tags", {})
        province = first_tag(tags, PROVINCE_KEYS)
        district = first_tag(tags, DISTRICT_KEYS)
        subdistrict = first_tag(tags, SUBDISTRICT_KEYS)

        # กรองเพิ่มตามค่าที่ตั้งไว้ (ถ้ามี)
        if DISTRICT is not None and district != DISTRICT:
            continue
        if SUBDISTRICT is not None and subdistrict != SUBDISTRICT:
            continue

        rows.append(
            {
                "latitude": el["lat"],
                "longitude": el["lon"],
                "province": province,
                "district": district,
                "subdistrict": subdistrict,
            }
        )

    print(f"ดึงข้อมูลได้ {len(rows)} จุด")
    return rows


def create_map(rows: list[dict]) -> None:
    """สร้างแผนที่ folium พร้อม MarkerCluster แล้วบันทึกเป็นไฟล์ HTML"""
    if not rows:
        print("ไม่พบข้อมูลตามเงื่อนไขที่กำหนด จึงไม่สร้างแผนที่")
        return

    center_lat = sum(r["latitude"] for r in rows) / len(rows)
    center_lon = sum(r["longitude"] for r in rows) / len(rows)

    fmap = folium.Map(location=[center_lat, center_lon], zoom_start=11)
    cluster = MarkerCluster().add_to(fmap)

    for r in rows:
        popup_html = (
            f"<b>จังหวัด:</b> {r['province'] or '-'}<br>"
            f"<b>อำเภอ:</b> {r['district'] or '-'}<br>"
            f"<b>ตำบล:</b> {r['subdistrict'] or '-'}"
        )
        folium.Marker(
            location=[r["latitude"], r["longitude"]],
            popup=folium.Popup(popup_html, max_width=300),
        ).add_to(cluster)

    output_path = Path(OUTPUT_HTML).resolve()
    fmap.save(str(output_path))
    print(f"บันทึกแผนที่เรียบร้อย: {output_path}")

    webbrowser.open(output_path.as_uri())


def main() -> None:
    rows = fetch_data()
    create_map(rows)


if __name__ == "__main__":
    main()
