"""ค่าคงที่ทั้งหมดของโปรเจกต์จำแนกการใช้ที่ดิน 4 ประเภท แถวอยุธยา

ทุกสคริปต์ต้อง import ค่าจากไฟล์นี้ โดยเฉพาะ FEATURE_NAMES ซึ่งเป็นตัวกัน
บั๊กลำดับ band สลับระหว่างตอนฝึกกับตอนพยากรณ์
"""

# --- ขอบเขตพื้นที่ศึกษา (lon_min, lat_min, lon_max, lat_max) ---
AOI_BOUNDS = (100.45, 14.25, 100.65, 14.45)

# --- BigQuery / GCP ---
PROJECT_ID = "ee-aum121236"
BQ_DATASET = "ML"
BQ_LOCATION = "US"  # ต้องตรงกับ region ของ bigquery-public-data
POINTS_TABLE = "osm_training4classes001"
TREES_TABLE = "rf_model_trees001"
MODEL_ID = "rf_4class_v1"

# กันค่าใช้จ่าย: job จะ abort แทนที่จะเรียกเงิน ถ้าจะสแกนเกินนี้
MAX_BYTES_BILLED = 20 * 1024**3  # 20 GB

# --- การสุ่มตัวอย่าง ---
SEED = 42
N_PER_CLASS = 200
OVERSAMPLE = 8  # จำนวน candidate ต่อ 1 จุดที่ต้องการ (rejection sampling)
MIN_POLY_AREA_M2 = 2000  # ตัดโพลิกอนเล็กกว่านี้ทิ้ง (~20 พิกเซล S2)
TRAIN_FRAC = 0.7

# --- ประเภทการใช้ที่ดิน ---
CLASSES = {1: "water", 2: "urban", 3: "agriculture", 4: "trees"}
CLASS_NAMES_TH = {1: "น้ำ", 2: "เมือง", 3: "เกษตร", 4: "ไม้ยืนต้น"}
# RGBA — class 0 = nodata (โปร่งใส)
CLASS_COLORS = {
    0: (0, 0, 0, 0),
    1: (0, 0, 255, 255),      # น้ำเงิน
    2: (255, 0, 0, 255),      # แดง
    3: (255, 255, 0, 255),    # เหลือง
    4: (0, 128, 0, 255),      # เขียว
}

# --- Features (ลำดับนี้ต้องเหมือนกันทุกที่) ---
FEATURE_NAMES = [
    "B2", "B3", "B4", "B8", "B11", "B12",
    "NDVI", "EVI", "NDWI", "NDBI",
]

# --- Sentinel-2: ฤดูแล้ง พ.ย. 2024 – เม.ย. 2025 ---
# ต้องเป็นช่วงต่อเนื่อง ห้ามใช้ calendarRange(11, 4) เพราะมันไม่ wrap ข้ามปี
S2_COLLECTION = "COPERNICUS/S2_SR_HARMONIZED"
S2_START = "2024-11-01"
S2_END = "2025-05-01"
S2_CLOUD_PCT = 60  # กรองหยาบก่อน mask รายพิกเซล
# SCL: 3=เงาเมฆ, 8=เมฆกลาง, 9=เมฆสูง, 10=cirrus, 11=หิมะ
SCL_MASK_VALUES = [3, 8, 9, 10, 11]

# --- Raster / การพยากรณ์ทั้งภาพ ---
WORK_CRS = "EPSG:32647"  # UTM 47N — ให้พิกเซลเป็นสี่เหลี่ยมจัตุรัสจริง
SCALE_M = 20
TILE_PX = 600  # 600*600*10 band*4 byte = 14.4 MB/tile (ลิมิต ~48 MB)
NODATA_SENTINEL = -9999
EE_HIGH_VOLUME = "https://earthengine-highvolume.googleapis.com"

# --- Random Forest ---
N_ESTIMATORS = 100

# --- ไฟล์ผลลัพธ์ ---
OUT_DIR = "outputs"
FEATURES_CSV = "outputs/features.csv"
MODEL_PATH = "outputs/rf_model.joblib"
METRICS_JSON = "outputs/metrics.json"
CONFUSION_PNG = "outputs/confusion_matrix.png"
IMPORTANCE_PNG = "outputs/feature_importance.png"
CLASSIFIED_TIF = "outputs/classified.tif"
TRUECOLOUR_TIF = "outputs/truecolour.tif"
MAP_HTML = "outputs/ayutthaya_landuse_map.html"


def aoi_wkt() -> str:
    """AOI เป็น WKT polygon สำหรับฝังตรงๆ ใน SQL (ห้าม join CTE — จะเสีย cluster pruning)"""
    x0, y0, x1, y1 = AOI_BOUNDS
    return (
        f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0}))"
    )


def points_table_fqn() -> str:
    return f"{PROJECT_ID}.{BQ_DATASET}.{POINTS_TABLE}"


def trees_table_fqn() -> str:
    return f"{PROJECT_ID}.{BQ_DATASET}.{TREES_TABLE}"
