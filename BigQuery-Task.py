# -*- coding: utf-8 -*-
"""
BigQuery-Task.py
ดึงข้อมูลจุด (points) จาก OpenStreetMap บน Google BigQuery
แล้วสร้างแผนที่ Interactive Map (folium + MarkerCluster) บันทึกเป็นไฟล์ HTML

ตารางที่ใช้: bigquery-public-data.geo_openstreetmap.planet_features
"""

import sys
import webbrowser
from pathlib import Path

# บังคับ output เป็น UTF-8 เพื่อให้ print ภาษาไทยบน Windows console ได้
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

import folium
from folium.plugins import MarkerCluster
from google.cloud import bigquery

# ============================================================
# ตัวแปรตั้งค่า (แก้ไขได้ตามต้องการ)
# ============================================================
PROJECT_ID = "ee-aum121236"  # Google Cloud project ที่ใช้คิดค่า query
PROVINCE = "กรุงเทพมหานคร"   # จังหวัด (None = ไม่กรอง) — OSM ในไทยเก็บเป็นภาษาไทย
DISTRICT = None             # อำเภอ/เขต (None = ไม่กรอง)
SUBDISTRICT = None          # ตำบล/แขวง (None = ไม่กรอง)
MAX_RECORDS = 5000          # จำนวนแถวสูงสุดที่ดึงจาก BigQuery
OUTPUT_HTML = "bigquery_interactive_map.html"

# Tag ใน all_tags ที่อาจใช้แทนข้อมูลเขตการปกครองแต่ละระดับ
PROVINCE_KEYS = ["addr:province", "addr:state"]
DISTRICT_KEYS = ["addr:district", "addr:county", "addr:city"]
SUBDISTRICT_KEYS = ["addr:subdistrict", "addr:suburb", "addr:village"]


def build_query() -> str:
    """สร้างคำสั่ง SQL สำหรับดึงพิกัดและข้อมูลเขตการปกครองจาก all_tags"""

    def tag_lookup(keys: list[str], alias: str) -> str:
        key_list = ", ".join(f"'{k}'" for k in keys)
        return (
            f"(SELECT value FROM UNNEST(all_tags) "
            f"WHERE key IN ({key_list}) LIMIT 1) AS {alias}"
        )

    return f"""
    WITH points AS (
        SELECT
            ST_X(geometry) AS longitude,
            ST_Y(geometry) AS latitude,
            {tag_lookup(PROVINCE_KEYS, "province")},
            {tag_lookup(DISTRICT_KEYS, "district")},
            {tag_lookup(SUBDISTRICT_KEYS, "subdistrict")}
        FROM `bigquery-public-data.geo_openstreetmap.planet_features`
        WHERE feature_type = 'points'
    )
    SELECT longitude, latitude, province, district, subdistrict
    FROM points
    WHERE province IS NOT NULL
      AND (@province IS NULL OR province = @province)
      AND (@district IS NULL OR district = @district)
      AND (@subdistrict IS NULL OR subdistrict = @subdistrict)
    LIMIT @max_records
    """


def fetch_data() -> list[bigquery.Row]:
    """เชื่อมต่อ BigQuery แล้วดึงข้อมูลตามเงื่อนไขที่ตั้งค่าไว้"""
    client = bigquery.Client(project=PROJECT_ID)

    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("province", "STRING", PROVINCE),
            bigquery.ScalarQueryParameter("district", "STRING", DISTRICT),
            bigquery.ScalarQueryParameter("subdistrict", "STRING", SUBDISTRICT),
            bigquery.ScalarQueryParameter("max_records", "INT64", MAX_RECORDS),
        ]
    )

    print("กำลังรัน Query บน BigQuery ...")
    rows = list(client.query(build_query(), job_config=job_config).result())
    print(f"ดึงข้อมูลได้ {len(rows)} แถว")
    return rows


def create_map(rows: list[bigquery.Row]) -> None:
    """สร้างแผนที่ folium พร้อม MarkerCluster แล้วบันทึกเป็นไฟล์ HTML"""
    if not rows:
        print("ไม่พบข้อมูลตามเงื่อนไขที่กำหนด จึงไม่สร้างแผนที่")
        return

    # ใช้ค่าเฉลี่ยของพิกัดเป็นจุดกึ่งกลางแผนที่
    center_lat = sum(r.latitude for r in rows) / len(rows)
    center_lon = sum(r.longitude for r in rows) / len(rows)

    fmap = folium.Map(location=[center_lat, center_lon], zoom_start=11)
    cluster = MarkerCluster().add_to(fmap)

    for r in rows:
        popup_html = (
            f"<b>จังหวัด:</b> {r.province or '-'}<br>"
            f"<b>อำเภอ:</b> {r.district or '-'}<br>"
            f"<b>ตำบล:</b> {r.subdistrict or '-'}"
        )
        folium.Marker(
            location=[r.latitude, r.longitude],
            popup=folium.Popup(popup_html, max_width=300),
        ).add_to(cluster)

    output_path = Path(OUTPUT_HTML).resolve()
    fmap.save(str(output_path))
    print(f"บันทึกแผนที่เรียบร้อย: {output_path}")

    # เปิดไฟล์ HTML อัตโนมัติ
    webbrowser.open(output_path.as_uri())


def main() -> None:
    rows = fetch_data()
    create_map(rows)


if __name__ == "__main__":
    main()
