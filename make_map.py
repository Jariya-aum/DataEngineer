"""ขั้น 6: แผนที่ interactive แบบไฟล์ HTML เดี่ยว เปิดในเบราว์เซอร์ได้เลย

    python make_map.py

เลเยอร์: ภาพ S2 สีจริง / ผลจำแนก 4 สี / จุดตัวอย่าง 800 จุด — เปิด-ปิด ซูม เลื่อนได้

ทำไมไม่ใช้ geemap/leafmap: localtileserver ฝัง URL localhost ลงในแผนที่
พอ process จบ URL ตาย ไฟล์ HTML จะกลายเป็นแผนที่เปล่า จึงฝังภาพเป็น base64 แทน
"""

import sys
import base64
import io
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

import numpy as np
import folium
from PIL import Image

import config as C
from pipeline import bq_client, log


def read_as_wgs84(path, nearest):
    """อ่าน GeoTIFF (UTM) แล้ว reproject เป็น EPSG:4326

    จำเป็นเพราะ Leaflet ImageOverlay รับ bounds เป็น lat/lon แล้วยืดภาพเชิงเส้น
    ถ้าส่ง raster UTM เข้าไปตรงๆ ภาพจะเบี้ยว
    ผลจำแนกต้องใช้ nearest ห้าม bilinear เพราะจะสร้างค่ากลางระหว่าง class ขึ้นมา
    """
    import rasterio
    from rasterio.warp import calculate_default_transform, reproject, Resampling

    with rasterio.open(path) as src:
        dst_crs = "EPSG:4326"
        transform, w, h = calculate_default_transform(
            src.crs, dst_crs, src.width, src.height, *src.bounds
        )
        out = np.zeros((src.count, h, w), dtype=src.dtypes[0])
        for b in range(src.count):
            reproject(
                source=rasterio.band(src, b + 1),
                destination=out[b],
                src_transform=src.transform, src_crs=src.crs,
                dst_transform=transform, dst_crs=dst_crs,
                resampling=Resampling.nearest if nearest else Resampling.bilinear,
            )
        west, north = transform * (0, 0)
        east, south = transform * (w, h)
    return out, [[south, west], [north, east]]


def data_uri(img: Image.Image, fmt: str) -> str:
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.convert("RGB").save(buf, "JPEG", quality=85)
    else:
        img.save(buf, "PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f"data:image/{fmt.lower()};base64,{b64}"


def main():
    # --- ผลจำแนก -> PNG มี alpha สำหรับ nodata ---
    cls, cls_bounds = read_as_wgs84(C.CLASSIFIED_TIF, nearest=True)
    lut = np.zeros((256, 4), dtype=np.uint8)
    for k, v in C.CLASS_COLORS.items():
        lut[k] = v
    cls_png = Image.fromarray(lut[cls[0]], mode="RGBA")

    # --- ภาพสีจริง -> JPEG (ทึบทั้งภาพ ไม่ต้องใช้ alpha, PNG จะโตกว่ามาก) ---
    tc, tc_bounds = read_as_wgs84(C.TRUECOLOUR_TIF, nearest=False)
    tc_jpg = Image.fromarray(np.transpose(tc, (1, 2, 0)), mode="RGB")

    x0, y0, x1, y1 = C.AOI_BOUNDS
    m = folium.Map(location=[(y0 + y1) / 2, (x0 + x1) / 2], zoom_start=12,
                   tiles="OpenStreetMap")

    folium.raster_layers.ImageOverlay(
        image=data_uri(tc_jpg, "JPEG"), bounds=tc_bounds,
        name="ภาพ Sentinel-2 สีจริง", opacity=1.0, z_index=1,
    ).add_to(m)
    folium.raster_layers.ImageOverlay(
        image=data_uri(cls_png, "PNG"), bounds=cls_bounds,
        name="ผลการจำแนก 4 ประเภท", opacity=0.7, z_index=2,
    ).add_to(m)

    # --- จุดตัวอย่าง (ไม่ใช้ MarkerCluster จะบังการกระจายตัวเชิงพื้นที่) ---
    pts = bq_client().query(
        f"SELECT class_id, class_name, longitude, latitude, src_tag_value, random "
        f"FROM `{C.points_table_fqn()}`"
    ).to_dataframe()
    fg = folium.FeatureGroup(name=f"จุดตัวอย่าง {len(pts)} จุด", show=False)
    hexcol = {k: "#%02x%02x%02x" % v[:3] for k, v in C.CLASS_COLORS.items()}
    for r in pts.itertuples():
        folium.CircleMarker(
            [r.latitude, r.longitude], radius=3,
            color="#000", weight=1, fill=True,
            fill_color=hexcol[r.class_id], fill_opacity=1,
            popup=folium.Popup(
                f"<b>{C.CLASS_NAMES_TH[r.class_id]}</b> ({r.class_name})<br>"
                f"tag: {r.src_tag_value}<br>"
                f"ชุด: {'train' if r.random < C.TRAIN_FRAC else 'test'}",
                max_width=250),
        ).add_to(fg)
    fg.add_to(m)

    folium.LayerControl(collapsed=False).add_to(m)

    legend = "".join(
        f'<div><i style="background:{hexcol[k]}"></i>{C.CLASS_NAMES_TH[k]} '
        f'({C.CLASSES[k]})</div>'
        for k in sorted(C.CLASSES)
    )
    m.get_root().html.add_child(folium.Element(f"""
<div style="position:fixed;bottom:24px;left:24px;z-index:9999;background:#fff;
  padding:10px 14px;border:1px solid #999;border-radius:6px;
  font:13px 'Segoe UI',Tahoma,sans-serif;line-height:1.7">
<b>การใช้ที่ดิน</b>{legend}
<style>i{{display:inline-block;width:14px;height:14px;margin-right:7px;
  border:1px solid #444;vertical-align:-2px}}</style></div>"""))

    Path(C.OUT_DIR).mkdir(exist_ok=True)
    m.save(C.MAP_HTML)
    size = Path(C.MAP_HTML).stat().st_size / 1024**2
    log(f"บันทึกแผนที่ -> {C.MAP_HTML} ({size:.1f} MB)")


if __name__ == "__main__":
    main()
