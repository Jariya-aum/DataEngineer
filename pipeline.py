"""Pipeline จำแนกการใช้ที่ดิน 4 ประเภท แถวอยุธยา

รันทีละขั้น:
    python pipeline.py 1     # สร้าง label 800 จุดลง BigQuery
    python pipeline.py 2     # ดึง 10 features จาก Sentinel-2
    python pipeline.py 3     # แบ่ง 70:30 + ฝึก Random Forest
    python pipeline.py 4     # ประเมินผล -> รายงาน HTML
    python pipeline.py 7     # เก็บ decision trees ลง BigQuery + โหลดกลับพิสูจน์
    python pipeline.py 5     # พยากรณ์ทั้งภาพ -> GeoTIFF
    python pipeline.py all   # รันทั้งหมดตามลำดับ
"""

import sys
import io
import json
import time
from pathlib import Path

# Windows: console default เป็น cp874 ทำให้ print ภาษาไทยพัง
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

import numpy as np
import pandas as pd

import config as C


# ---------------------------------------------------------------- helpers

def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def outdir() -> Path:
    p = Path(C.OUT_DIR)
    p.mkdir(exist_ok=True)
    return p


def bq_client():
    from google.cloud import bigquery
    return bigquery.Client(project=C.PROJECT_ID)


def ensure_dataset(client) -> None:
    from google.cloud import bigquery
    from google.api_core import exceptions
    ds_id = f"{C.PROJECT_ID}.{C.BQ_DATASET}"
    try:
        client.get_dataset(ds_id)
    except exceptions.NotFound:
        ds = bigquery.Dataset(ds_id)
        ds.location = C.BQ_LOCATION
        client.create_dataset(ds)
        log(f"สร้าง dataset {ds_id} (location={C.BQ_LOCATION})")


def run_query(client, sql: str, label: str = "query"):
    """รัน query พร้อมกันค่าใช้จ่าย

    ตัวกันจริงคือ maximum_bytes_billed ซึ่งบังคับกับ bytes ที่เรียกเงินจริง
    ส่วน dry-run ใช้แค่แสดงผล ห้ามเอามาตัดสินใจ เพราะมันไม่นับ cluster pruning
    เลยประเมินสูงเกินจริงมาก (เคสนี้ dry-run 270 GB แต่สแกนจริง 1.9 GB)
    """
    from google.cloud import bigquery

    try:
        dry = client.query(
            sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
        )
        log(
            f"{label}: dry-run ประเมิน {dry.total_bytes_processed / 1024**3:.1f} GB "
            f"(ยังไม่นับ cluster pruning จะสแกนจริงน้อยกว่านี้มาก)"
        )
    except Exception as e:  # dry-run พังไม่ใช่เหตุให้หยุด ตัวกันจริงอยู่ข้างล่าง
        log(f"{label}: dry-run ไม่สำเร็จ ({str(e).splitlines()[0][:80]}) — ข้ามไป")

    job = client.query(
        sql, job_config=bigquery.QueryJobConfig(maximum_bytes_billed=C.MAX_BYTES_BILLED)
    )
    df = job.to_dataframe()
    gb = job.total_bytes_billed / 1024**3
    log(f"{label}: เสร็จ สแกนจริง {gb:.2f} GB (~${gb / 1024 * 5:.3f}) ได้ {len(df):,} แถว")
    return df


def ee_init():
    import ee
    ee.Initialize(project=C.PROJECT_ID, opt_url=C.EE_HIGH_VOLUME)
    return ee


def s2_composite(ee, aoi):
    """ภาพ Sentinel-2 median ฤดูแล้ง พร้อม 10 features

    หมายเหตุสำคัญ:
    - S2_SR_HARMONIZED จัดการ BOA offset ให้แล้ว ห้ามลบ 1000 เอง แค่หาร 10000
    - EVI ต้องคำนวณบน reflectance 0-1 (ตัว +1 ในสูตรสมมติแบบนั้น) และต้อง clamp
      เพราะตัวส่วนเข้าใกล้ 0 บนน้ำ ทำให้ค่าระเบิด
    """
    col = (
        ee.ImageCollection(C.S2_COLLECTION)
        .filterBounds(aoi)
        .filterDate(C.S2_START, C.S2_END)  # ต้องเป็นช่วงต่อเนื่อง ห้ามใช้ calendarRange
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", C.S2_CLOUD_PCT))
    )

    def mask_clouds(img):
        scl = img.select("SCL")
        keep = scl.neq(C.SCL_MASK_VALUES[0])
        for v in C.SCL_MASK_VALUES[1:]:
            keep = keep.And(scl.neq(v))
        return img.updateMask(keep)

    n = col.size()
    base = col.map(mask_clouds).median().divide(10000).clamp(0, 1)

    b2, b3, b4 = base.select("B2"), base.select("B3"), base.select("B4")
    b8, b11, b12 = base.select("B8"), base.select("B11"), base.select("B12")

    ndvi = b8.subtract(b4).divide(b8.add(b4)).rename("NDVI")
    ndwi = b3.subtract(b8).divide(b3.add(b8)).rename("NDWI")
    ndbi = b11.subtract(b8).divide(b11.add(b8)).rename("NDBI")
    evi = (
        b8.subtract(b4)
        .multiply(2.5)
        .divide(b8.add(b4.multiply(6)).subtract(b2.multiply(7.5)).add(1))
        .clamp(-1, 1)
        .rename("EVI")
    )

    img = (
        base.select(["B2", "B3", "B4", "B8", "B11", "B12"])
        .addBands([ndvi, evi, ndwi, ndbi])
        .select(C.FEATURE_NAMES)
        .toFloat()
    )
    return img, n


# ---------------------------------------------------------------- step 1

def step1_labels():
    """สร้างข้อมูล Label (Y): รูปปิด OSM -> 4 ประเภท -> สุ่ม 200 จุด/ประเภท"""
    log("=== ขั้น 1: สร้าง Label จาก OpenStreetMap ===")
    client = bq_client()
    ensure_dataset(client)

    sql = Path("sql/01_sample_points.sql").read_text(encoding="utf-8").format(
        aoi_wkt=C.aoi_wkt(),
        seed=C.SEED,
        n_per_class=C.N_PER_CLASS,
        oversample=C.OVERSAMPLE,
        min_area=C.MIN_POLY_AREA_M2,
    )
    df = run_query(client, sql, "สุ่มจุดตัวอย่าง")

    counts = df.groupby(["class_id", "class_name"]).size().reset_index(name="n")
    log("จำนวนจุดต่อประเภท:")
    print(counts.to_string(index=False))

    short = counts[counts["n"] < C.N_PER_CLASS]
    if len(short) or len(counts) < 4:
        raise RuntimeError(
            f"บางประเภทได้จุดไม่ครบ {C.N_PER_CLASS} จุด:\n{short.to_string(index=False)}\n"
            "แก้ด้วยการขยาย tag list ใน sql/01_sample_points.sql "
            "(ไม่ใช่เพิ่ม OVERSAMPLE)"
        )

    # load เข้า ML (asia-southeast3) จากฝั่ง client เพราะ query รันที่ US
    from google.cloud import bigquery
    job = client.load_table_from_dataframe(
        df,
        C.points_table_fqn(),
        job_config=bigquery.LoadJobConfig(write_disposition="WRITE_TRUNCATE"),
    )
    job.result()
    log(f"รวม {len(df)} จุด -> {C.points_table_fqn()}")


# ---------------------------------------------------------------- step 2

def step2_features():
    """ดึงค่า 10 features จากภาพ Sentinel-2 ที่ตำแหน่งจุดตัวอย่าง"""
    log("=== ขั้น 2: ดึง Features จาก Sentinel-2 ===")
    ee = ee_init()
    client = bq_client()

    pts = client.query(
        f"SELECT point_id, class_id, longitude, latitude, random "
        f"FROM `{C.points_table_fqn()}` ORDER BY point_id"
    ).to_dataframe()
    log(f"อ่านจุดตัวอย่าง {len(pts)} จุดจาก BigQuery")

    x0, y0, x1, y1 = C.AOI_BOUNDS
    aoi = ee.Geometry.Rectangle([x0, y0, x1, y1])
    img, n_img = s2_composite(ee, aoi)
    log(f"ภาพ S2 ในช่วง {C.S2_START} ถึง {C.S2_END}: {n_img.getInfo()} ภาพ")

    fc = ee.FeatureCollection([
        ee.Feature(
            ee.Geometry.Point([float(r.longitude), float(r.latitude)]),
            {"point_id": int(r.point_id)},
        )
        for r in pts.itertuples()
    ])

    # crs/scale ต้องตรงกับตอนพยากรณ์ในขั้น 5 ไม่งั้นเกิด train/serve skew
    sampled = img.sampleRegions(
        collection=fc, scale=C.SCALE_M, projection=C.WORK_CRS, geometries=False
    ).getInfo()

    rows = [f["properties"] for f in sampled["features"]]
    feat = pd.DataFrame(rows)
    log(f"sampleRegions คืนมา {len(feat)} จุด (ส่งไป {len(pts)})")

    if len(feat) < len(pts):
        lost = len(pts) - len(feat)
        log(f"เตือน: หายไป {lost} จุด (ตกบนพิกเซลที่ถูก mask)")

    df = pts.merge(feat, on="point_id", how="inner")
    missing = [c for c in C.FEATURE_NAMES if c not in df.columns]
    if missing:
        raise RuntimeError(f"ขาดคอลัมน์ feature: {missing}")
    df = df.dropna(subset=C.FEATURE_NAMES)

    per_class = df.groupby("class_id").size()
    log("จำนวนจุดที่ใช้ได้ต่อประเภท:")
    print(per_class.to_string())

    outdir()
    df.to_csv(C.FEATURES_CSV, index=False, encoding="utf-8")
    log(f"บันทึก {len(df)} แถว -> {C.FEATURES_CSV}")


# ---------------------------------------------------------------- step 3

def _load_features():
    df = pd.read_csv(C.FEATURES_CSV)
    X = df[C.FEATURE_NAMES].to_numpy(dtype=np.float64)
    y = df["class_id"].to_numpy(dtype=np.int64)
    is_train = df["random"].to_numpy() < C.TRAIN_FRAC
    return df, X, y, is_train


def step3_train():
    """แบ่ง train/test 70:30 ด้วยคอลัมน์ random แล้วฝึก Random Forest 100 ต้น"""
    log("=== ขั้น 3: แบ่ง 70:30 + ฝึก Random Forest ===")
    from sklearn.ensemble import RandomForestClassifier
    import joblib

    df, X, y, is_train = _load_features()
    log(f"train {is_train.sum()} แถว / test {(~is_train).sum()} แถว")
    split = (
        df.assign(ชุด=np.where(is_train, "train", "test"))
        .groupby(["class_id", "ชุด"]).size().unstack(fill_value=0)
    )
    print(split.to_string())

    clf = RandomForestClassifier(
        n_estimators=C.N_ESTIMATORS, random_state=C.SEED, n_jobs=-1
    )
    clf.fit(X[is_train], y[is_train])

    outdir()
    joblib.dump({"clf": clf, "feature_names": C.FEATURE_NAMES}, C.MODEL_PATH)
    log(f"ฝึกเสร็จ ({C.N_ESTIMATORS} ต้น, seed={C.SEED}) -> {C.MODEL_PATH}")


# ---------------------------------------------------------------- step 4

def step4_evaluate():
    """ประเมินผล: Confusion Matrix, Overall Accuracy, Kappa, Variable Importance"""
    log("=== ขั้น 4: ประเมินผล ===")
    from sklearn.metrics import (
        confusion_matrix, accuracy_score, cohen_kappa_score, classification_report,
    )
    import joblib

    bundle = joblib.load(C.MODEL_PATH)
    clf = bundle["clf"]
    assert bundle["feature_names"] == C.FEATURE_NAMES, "ลำดับ feature ไม่ตรงกับตอนฝึก"

    df, X, y, is_train = _load_features()
    y_true, y_pred = y[~is_train], clf.predict(X[~is_train])

    labels = sorted(C.CLASSES)
    cm = confusion_matrix(y_true, y_pred, labels=labels)
    oa = accuracy_score(y_true, y_pred)
    kappa = cohen_kappa_score(y_true, y_pred)
    imp = dict(zip(C.FEATURE_NAMES, clf.feature_importances_))

    print(f"\nOverall Accuracy : {oa:.4f}")
    print(f"Kappa            : {kappa:.4f}\n")
    print("Confusion Matrix (แถว=จริง, คอลัมน์=ทำนาย)")
    print(pd.DataFrame(cm,
                       index=[C.CLASSES[i] for i in labels],
                       columns=[C.CLASSES[i] for i in labels]).to_string())
    print("\n" + classification_report(
        y_true, y_pred, labels=labels,
        target_names=[C.CLASSES[i] for i in labels], zero_division=0))
    print("Variable Importance")
    for k, v in sorted(imp.items(), key=lambda t: -t[1]):
        print(f"  {k:6s} {v:.4f}  {'#' * int(round(v * 200))}")

    metrics = {
        "overall_accuracy": float(oa),
        "kappa": float(kappa),
        "n_train": int(is_train.sum()),
        "n_test": int((~is_train).sum()),
        "labels": [C.CLASSES[i] for i in labels],
        "confusion_matrix": cm.tolist(),
        "variable_importance": {k: float(v) for k, v in imp.items()},
        "s2_start": C.S2_START,
        "s2_end": C.S2_END,
    }
    outdir()
    Path(C.METRICS_JSON).write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_report_html(metrics)
    log(f"บันทึก -> {C.METRICS_JSON} และ outputs/report.html")


def _write_report_html(m: dict) -> None:
    """รายงาน HTML แทนกราฟ matplotlib (matplotlib ถูก Smart App Control บล็อกบนเครื่องนี้)"""
    labels = m["labels"]
    cm = m["confusion_matrix"]
    row_tot = [sum(r) for r in cm]
    mx = max(max(r) for r in cm) or 1

    cells = ""
    for i, lab in enumerate(labels):
        tds = ""
        for j in range(len(labels)):
            v = cm[i][j]
            shade = v / mx
            bg = f"rgba(37,99,235,{shade:.3f})"
            fg = "#fff" if shade > 0.55 else "#111"
            diag = "border:2px solid #16a34a;" if i == j else ""
            tds += f'<td style="background:{bg};color:{fg};{diag}">{v}</td>'
        recall = cm[i][i] / row_tot[i] if row_tot[i] else 0
        cells += f"<tr><th>{lab}</th>{tds}<td class='pa'>{recall:.3f}</td></tr>"

    imp = sorted(m["variable_importance"].items(), key=lambda t: -t[1])
    imx = imp[0][1] or 1
    bars = "".join(
        f"<tr><th>{k}</th><td class='bar'>"
        f"<div style='width:{v / imx * 100:.1f}%'></div></td>"
        f"<td class='pa'>{v:.4f}</td></tr>"
        for k, v in imp
    )

    html = f"""<meta charset="utf-8"><title>ผลการจำแนกการใช้ที่ดิน อยุธยา</title>
<style>
 body{{font-family:'Segoe UI',Tahoma,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#111}}
 h1{{font-size:1.4rem}} h2{{font-size:1.1rem;margin-top:2rem}}
 table{{border-collapse:collapse;margin:.5rem 0}}
 td,th{{border:1px solid #d4d4d8;padding:.4rem .7rem;text-align:center}}
 th{{background:#f4f4f5;font-weight:600}}
 .kpi{{display:flex;gap:1rem;margin:1rem 0}}
 .kpi div{{border:1px solid #d4d4d8;border-radius:8px;padding:.8rem 1.4rem}}
 .kpi b{{display:block;font-size:1.6rem;color:#2563eb}}
 .pa{{background:#fafafa;font-variant-numeric:tabular-nums}}
 .bar{{width:340px;padding:0}} .bar div{{height:18px;background:#2563eb}}
 small{{color:#52525b}}
</style>
<h1>ผลการจำแนกการใช้ที่ดิน 4 ประเภท — อยุธยา</h1>
<small>Sentinel-2 {m['s2_start']} ถึง {m['s2_end']} · Random Forest {C.N_ESTIMATORS} ต้น ·
seed {C.SEED} · train {m['n_train']} / test {m['n_test']}</small>
<div class="kpi">
  <div>Overall Accuracy<b>{m['overall_accuracy']:.3f}</b></div>
  <div>Kappa<b>{m['kappa']:.3f}</b></div>
</div>
<h2>Confusion Matrix <small>(แถว = ค่าจริง, คอลัมน์ = ค่าทำนาย)</small></h2>
<table><tr><th></th>{''.join(f'<th>{l}</th>' for l in labels)}<th class="pa">Recall</th></tr>
{cells}</table>
<h2>Variable Importance</h2>
<table>{bars}</table>
"""
    Path(C.OUT_DIR, "report.html").write_text(html, encoding="utf-8")


# ---------------------------------------------------------------- step 7

def _trees_to_rows(clf):
    """แปลง sklearn tree_ เป็นแถวสำหรับ BigQuery (หนึ่งแถว = หนึ่ง node)"""
    rows = []
    for tid, est in enumerate(clf.estimators_):
        t = est.tree_
        # ตั้งแต่ sklearn 1.3 value เป็นสัดส่วนอยู่แล้ว แต่ normalize ให้ชัดเจน
        # เพื่อไม่ให้ขึ้นกับเวอร์ชัน
        val = t.value.reshape(t.node_count, -1).astype(float)
        val = val / val.sum(axis=1, keepdims=True)
        for nid in range(t.node_count):
            leaf = t.children_left[nid] == -1
            rows.append({
                "model_id": C.MODEL_ID,
                "tree_id": tid,
                "node_id": nid,
                "is_leaf": bool(leaf),
                "children_left": None if leaf else int(t.children_left[nid]),
                "children_right": None if leaf else int(t.children_right[nid]),
                "feature": None if leaf else int(t.feature[nid]),
                "feature_name": None if leaf else C.FEATURE_NAMES[t.feature[nid]],
                "threshold": None if leaf else float(t.threshold[nid]),
                "value": val[nid].tolist(),
                "predicted_class": int(clf.classes_[val[nid].argmax()]) if leaf else None,
            })
    return pd.DataFrame(rows)


def _predict_from_rows(df_trees, X, classes):
    """เดินต้นไม้แบบ vectorized จากตาราง BigQuery — ไม่ต้อง unpickle

    ต้องเป็น soft voting (เฉลี่ย proba) ให้ตรงกับ RandomForestClassifier
    ถ้าใช้ majority vote ของ label ผลจะต่างกันเงียบๆ
    """
    proba = np.zeros((len(X), len(classes)), dtype=np.float64)
    for tid, g in df_trees.groupby("tree_id"):
        g = g.sort_values("node_id")
        cl = g["children_left"].fillna(-1).to_numpy(dtype=np.int64)
        cr = g["children_right"].fillna(-1).to_numpy(dtype=np.int64)
        fe = g["feature"].fillna(0).to_numpy(dtype=np.int64)
        th = g["threshold"].fillna(0.0).to_numpy(dtype=np.float64)
        val = np.vstack([np.asarray(v, dtype=np.float64) for v in g["value"]])

        idx = np.zeros(len(X), dtype=np.int64)
        while True:
            internal = cl[idx] != -1
            if not internal.any():
                break
            sub = np.flatnonzero(internal)
            node = idx[sub]
            go_left = X[sub, fe[node]] <= th[node]  # sklearn ใช้ <= ไปซ้าย
            idx[sub] = np.where(go_left, cl[node], cr[node])
        proba += val[idx]
    return classes[(proba / df_trees["tree_id"].nunique()).argmax(axis=1)]


def step7_model_to_bq():
    """เก็บ decision trees ลง BigQuery แล้วโหลดกลับมาพิสูจน์ว่าใช้ซ้ำได้"""
    log("=== ขั้น 7: เก็บ decision trees ลง BigQuery ===")
    from google.cloud import bigquery
    import joblib

    clf = joblib.load(C.MODEL_PATH)["clf"]
    df_trees = _trees_to_rows(clf)
    log(f"แปลงเป็น {len(df_trees):,} แถว ({C.N_ESTIMATORS} ต้น)")

    client = bq_client()
    ensure_dataset(client)
    client.load_table_from_dataframe(
        df_trees, C.trees_table_fqn(),
        job_config=bigquery.LoadJobConfig(write_disposition="WRITE_TRUNCATE"),
    ).result()
    log(f"บันทึก -> {C.trees_table_fqn()}")

    # โหลดกลับจาก BigQuery แล้วเทียบกับ sklearn
    back = client.query(
        f"SELECT * FROM `{C.trees_table_fqn()}` WHERE model_id = '{C.MODEL_ID}'"
    ).to_dataframe()
    log(f"โหลดกลับ {len(back):,} แถว")

    _, X, y, is_train = _load_features()
    Xt = X[~is_train]
    got = _predict_from_rows(back, Xt, clf.classes_)
    want = clf.predict(Xt)
    same = int((got == want).sum())
    if same != len(want):
        raise RuntimeError(f"โหลดกลับแล้วผลไม่ตรง: ตรง {same}/{len(want)}")
    log(f"ตรวจสอบผ่าน: โหลดจาก BigQuery ทำนายตรงกับ sklearn ทั้ง {len(want)} แถว")


# ---------------------------------------------------------------- step 5

def step5_predict():
    """พยากรณ์ทั้งภาพ -> GeoTIFF (ผลจำแนก + ภาพสีจริง)"""
    log("=== ขั้น 5: พยากรณ์ทั้งภาพ ===")
    import rasterio
    from rasterio.transform import from_origin
    from pyproj import Transformer
    import joblib

    clf = joblib.load(C.MODEL_PATH)["clf"]
    ee = ee_init()
    x0, y0, x1, y1 = C.AOI_BOUNDS
    aoi = ee.Geometry.Rectangle([x0, y0, x1, y1])
    img, _ = s2_composite(ee, aoi)
    img = img.unmask(C.NODATA_SENTINEL)  # แยกพิกเซล masked ออกจากค่า 0 จริง

    # แปลงมุมทั้ง 4 เป็น UTM (สี่เหลี่ยม lat/lon เป็นสี่เหลี่ยมคางหมูใน UTM)
    tf = Transformer.from_crs("EPSG:4326", C.WORK_CRS, always_xy=True)
    xs, ys = zip(*[tf.transform(a, b) for a, b in
                   [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]])
    s = C.SCALE_M
    ox = np.floor(min(xs) / s) * s
    oy = np.ceil(max(ys) / s) * s
    W = int(np.ceil((max(xs) - ox) / s))
    H = int(np.ceil((oy - min(ys)) / s))
    log(f"ภาพผลลัพธ์ {W} x {H} px ที่ {s} m ({C.WORK_CRS})")

    classified = np.zeros((H, W), dtype=np.uint8)   # 0 = nodata
    rgb = np.zeros((H, W, 3), dtype=np.uint8)
    nb = len(C.FEATURE_NAMES)

    tiles = [(r, c) for r in range(0, H, C.TILE_PX) for c in range(0, W, C.TILE_PX)]
    log(f"ดาวน์โหลด {len(tiles)} tiles")

    for i, (r0, c0) in enumerate(tiles, 1):
        th, tw = min(C.TILE_PX, H - r0), min(C.TILE_PX, W - c0)
        arr = ee.data.computePixels({
            "expression": img,
            "fileFormat": "NUMPY_NDARRAY",
            "bandIds": C.FEATURE_NAMES,
            "grid": {
                "dimensions": {"width": tw, "height": th},
                "affineTransform": {
                    "scaleX": s, "shearX": 0, "translateX": ox + c0 * s,
                    "shearY": 0, "scaleY": -s, "translateY": oy - r0 * s,
                },
                "crsCode": C.WORK_CRS,
            },
        })
        # index ด้วยชื่อ band เสมอ ห้ามใช้ตำแหน่ง
        stack = np.stack([arr[b] for b in C.FEATURE_NAMES], axis=-1)
        flat = stack.reshape(-1, nb).astype(np.float64)
        valid = (flat > C.NODATA_SENTINEL + 1).all(axis=1)

        out = np.zeros(flat.shape[0], dtype=np.uint8)
        if valid.any():
            out[valid] = clf.predict(flat[valid]).astype(np.uint8)
        classified[r0:r0 + th, c0:c0 + tw] = out.reshape(th, tw)

        # ภาพสีจริงได้ฟรีจาก B4/B3/B2 ที่ดาวน์โหลดมาแล้ว ไม่ต้องยิงเพิ่ม
        for k, b in enumerate(("B4", "B3", "B2")):
            band = np.clip(arr[b] / 0.3, 0, 1) * 255
            rgb[r0:r0 + th, c0:c0 + tw, k] = band.astype(np.uint8)

        log(f"  tile {i}/{len(tiles)} ({tw}x{th}) เสร็จ")

    transform = from_origin(ox, oy, s, s)
    outdir()
    with rasterio.open(C.CLASSIFIED_TIF, "w", driver="GTiff", height=H, width=W,
                       count=1, dtype="uint8", crs=C.WORK_CRS, transform=transform,
                       nodata=0, compress="deflate") as dst:
        dst.write(classified, 1)
    with rasterio.open(C.TRUECOLOUR_TIF, "w", driver="GTiff", height=H, width=W,
                       count=3, dtype="uint8", crs=C.WORK_CRS, transform=transform,
                       compress="deflate") as dst:
        for k in range(3):
            dst.write(rgb[:, :, k], k + 1)

    uniq, cnt = np.unique(classified, return_counts=True)
    log("สัดส่วนพื้นที่แต่ละประเภท:")
    for u, n in zip(uniq, cnt):
        name = "nodata" if u == 0 else C.CLASSES[int(u)]
        print(f"  {name:12s} {n / classified.size * 100:5.1f}%")
    log(f"บันทึก -> {C.CLASSIFIED_TIF}, {C.TRUECOLOUR_TIF}")


# ---------------------------------------------------------------- main

STEPS = {
    "1": step1_labels,
    "2": step2_features,
    "3": step3_train,
    "4": step4_evaluate,
    "5": step5_predict,
    "7": step7_model_to_bq,
}


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "all"
    if arg == "all":
        for k in sorted(STEPS):
            STEPS[k]()
    elif arg in STEPS:
        STEPS[arg]()
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
