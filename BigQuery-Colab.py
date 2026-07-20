# -*- coding: utf-8 -*-
# ============================================================
#  BigQuery Interactive Map — เวอร์ชันสำหรับ Google Colab
# ------------------------------------------------------------
#  วิธีใช้:
#   1) เปิด https://colab.research.google.com  ->  New notebook
#   2) ก๊อปโค้ดทั้งหมดนี้วางในเซลล์เดียว แล้วกด Run (Shift+Enter)
#   3) จะมีป๊อปอัปให้ล็อกอิน Google -> เลือกบัญชีที่มี project ee-aum121236
#   4) รอสักครู่ ไฟล์ bigquery_interactive_map.html จะถูกดาวน์โหลดอัตโนมัติ
#      (เปิดไฟล์นั้นในเบราว์เซอร์เพื่อดูแผนที่)
# ============================================================

# ---------- 1. ตัวแปรตั้งค่า (แก้ไขได้) ----------
PROJECT_ID = "ee-aum121236"
PROVINCE = "Bangkok"        # จังหวัด (None = ไม่กรอง)
DISTRICT = None             # อำเภอ/เขต (None = ไม่กรอง)
SUBDISTRICT = None          # ตำบล/แขวง (None = ไม่กรอง)
MAX_RECORDS = 5000
OUTPUT_HTML = "bigquery_interactive_map.html"

PROVINCE_KEYS = ["addr:province", "addr:state"]
DISTRICT_KEYS = ["addr:district", "addr:county", "addr:city"]
SUBDISTRICT_KEYS = ["addr:subdistrict", "addr:suburb", "addr:village"]

# ---------- 2. ติดตั้ง/นำเข้าไลบรารี ----------
try:
    import folium
except ImportError:
    import subprocess, sys
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "folium"])
    import folium

from folium.plugins import MarkerCluster
from google.cloud import bigquery

# ---------- 3. ล็อกอิน (เฉพาะบน Colab) ----------
try:
    from google.colab import auth
    auth.authenticate_user()
    print("ล็อกอินสำเร็จ")
except ImportError:
    print("ไม่ได้รันบน Colab — จะใช้ credentials ในเครื่องแทน")

# ---------- 4. สร้าง Query ----------
def tag_lookup(keys, alias):
    key_list = ", ".join(f"'{k}'" for k in keys)
    return (
        f"(SELECT value FROM UNNEST(all_tags) "
        f"WHERE key IN ({key_list}) LIMIT 1) AS {alias}"
    )

QUERY = f"""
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

# ---------- 5. รัน Query ----------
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
rows = list(client.query(QUERY, job_config=job_config).result())
print(f"ดึงข้อมูลได้ {len(rows)} แถว")

# ---------- 6. สร้างแผนที่ ----------
if rows:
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
    fmap.save(OUTPUT_HTML)
    print(f"บันทึกแผนที่เรียบร้อย: {OUTPUT_HTML}")

    # ดาวน์โหลดไฟล์ (เฉพาะบน Colab)
    try:
        from google.colab import files
        files.download(OUTPUT_HTML)
    except ImportError:
        pass
else:
    print("ไม่พบข้อมูลตามเงื่อนไขที่กำหนด")
