-- ขั้น 1: สร้างข้อมูล Label (Y)
-- ดึงรูปปิด (multipolygons) จาก OpenStreetMap ในกรอบพื้นที่อยุธยา
-- จัดกลุ่มเป็น 4 ประเภท แล้วสุ่มจุดแบบแบ่งชั้น (stratified) ประเภทละ {n_per_class} จุด
--
-- placeholder ที่ต้อง format จาก Python: {aoi_wkt} {seed}
--                                        {n_per_class} {oversample} {min_area}
--
-- หมายเหตุ: query นี้เป็น SELECT ล้วน ไม่มี CREATE TABLE
-- เพราะ bigquery-public-data อยู่ region US แต่ dataset ML ของเราอยู่ asia-southeast3
-- ถ้าใส่ CREATE TABLE ปลายทาง job จะถูกบังคับไปรันที่ asia แล้วอ่าน public data ไม่ได้
-- (BigQuery รายงานเป็น error 403 permission ซึ่งชวนเข้าใจผิด)
-- จึงดึงผลลัพธ์ 800 แถวมาฝั่ง client แล้ว load เข้า ML แทน

-- สุ่มแบบกำหนดผลได้จาก seed (RAND() ของ BigQuery ทำซ้ำไม่ได้)
-- MOD คืนค่าใน (-2^30, 2^30) แล้ว shift ให้เป็น [0,1)
-- ห้ามใช้ ABS(FARM_FINGERPRINT(s)) เพราะ overflow ที่ -2^63
CREATE TEMP FUNCTION u01(s STRING) AS (
  (MOD(FARM_FINGERPRINT(s), 1073741824) + 1073741824) / 2147483648.0
);

CREATE TEMP FUNCTION tagval(tags ARRAY<STRUCT<key STRING, value STRING>>, k STRING) AS (
  (SELECT t.value FROM UNNEST(tags) t WHERE t.key = k LIMIT 1)
);

WITH
-- อ่านจากตารางสาธารณะ: กรองด้วย WKT literal ตรงๆ เพื่อให้ cluster pruning ทำงาน
-- (ถ้า join กับ CTE จะเสีย pruning แล้วสแกนทั้ง 0.35 TB)
src AS (
  SELECT
    COALESCE(osm_way_id, osm_id)  AS src_osm_id,
    geometry,
    tagval(all_tags, 'natural')   AS t_natural,
    tagval(all_tags, 'water')     AS t_water,
    tagval(all_tags, 'landuse')   AS t_landuse,
    tagval(all_tags, 'building')  AS t_building,
    tagval(all_tags, 'historic')  AS t_historic,
    tagval(all_tags, 'amenity')   AS t_amenity
  FROM `bigquery-public-data.geo_openstreetmap.planet_features`
  WHERE feature_type = 'multipolygons'
    AND ST_INTERSECTS(geometry, ST_GEOGFROMTEXT('{aoi_wkt}'))
),

-- จัดกลุ่มเป็น 4 ประเภท
-- ลำดับ CASE สำคัญ: น้ำ -> ไม้ยืนต้น -> เมือง -> เกษตร
-- เพราะโพลิกอนมี tag ขัดกันได้ (เช่นบ่อน้ำในไร่นามีทั้ง landuse=farmland และ natural=water)
-- ให้ตัวที่แยกได้ชัดทางสเปกตรัมชนะก่อน
labeled AS (
  SELECT
    src_osm_id,
    geometry,
    CASE
      WHEN t_natural = 'water'
        OR t_water IN ('lake','pond','reservoir','river','canal','basin','oxbow','moat')
        OR t_landuse IN ('reservoir','basin','aquaculture','salt_pond')
        THEN 1
      WHEN t_natural = 'wood'
        OR t_landuse IN ('forest','orchard','plantation','vineyard')
        THEN 4
      WHEN t_landuse IN ('residential','commercial','industrial','retail','construction','garages')
        OR t_building IS NOT NULL
        OR t_historic IN ('ruins','archaeological_site')
        OR t_amenity = 'parking'
        THEN 2
      WHEN t_landuse IN ('farmland','farm','paddy','allotments','greenhouse_horticulture')
        THEN 3
    END AS class_id,
    -- เก็บ tag ต้นทางไว้ตรวจสอบย้อนหลังได้
    CASE
      WHEN t_natural IS NOT NULL  THEN CONCAT('natural=',  t_natural)
      WHEN t_water   IS NOT NULL  THEN CONCAT('water=',    t_water)
      WHEN t_landuse IS NOT NULL  THEN CONCAT('landuse=',  t_landuse)
      WHEN t_building IS NOT NULL THEN CONCAT('building=', t_building)
      WHEN t_historic IS NOT NULL THEN CONCAT('historic=', t_historic)
      WHEN t_amenity IS NOT NULL  THEN CONCAT('amenity=',  t_amenity)
    END AS src_tag_value
  FROM src
),

-- ตัดโพลิกอนเล็กกว่า {min_area} m2 ทิ้ง (เล็กกว่า ~20 พิกเซล S2 จะได้ mixed pixel)
-- และตัดเฉพาะส่วนที่อยู่ใน AOI เพื่อไม่ให้สุ่มจุดหลุดออกนอกกรอบ
polys AS (
  SELECT
    src_osm_id,
    class_id,
    src_tag_value,
    ST_INTERSECTION(geometry, ST_GEOGFROMTEXT('{aoi_wkt}')) AS geom
  FROM labeled
  WHERE class_id IS NOT NULL
),
polys2 AS (
  SELECT
    src_osm_id, class_id, src_tag_value, geom,
    ST_AREA(geom)        AS area_m2,
    ST_BOUNDINGBOX(geom) AS bb
  FROM polys
  WHERE ST_DIMENSION(geom) = 2
    AND ST_AREA(geom) >= {min_area}
),

-- จัดสรรจำนวน candidate ต่อโพลิกอน แบบถ่วงน้ำหนักตามพื้นที่
-- ทำให้ (1) class ที่มีโพลิกอนน้อยยังหาจุดครบ (2) ไม่ over-sample โพลิกอนเล็ก
alloc AS (
  SELECT *,
    LEAST(2000, GREATEST(5, CAST(CEIL(
      {n_per_class} * {oversample} *
      SAFE_DIVIDE(area_m2, SUM(area_m2) OVER (PARTITION BY class_id))
    ) AS INT64))) AS kmax
  FROM polys2
),

-- สุ่มจุดใน bounding box (BigQuery GIS ไม่มี ST_GeneratePoints)
cands AS (
  SELECT
    a.src_osm_id, a.class_id, a.src_tag_value, a.geom,
    ST_GEOGPOINT(
      a.bb.xmin + (a.bb.xmax - a.bb.xmin) * u01(FORMAT('%d|%d|%d|x', {seed}, a.src_osm_id, k)),
      a.bb.ymin + (a.bb.ymax - a.bb.ymin) * u01(FORMAT('%d|%d|%d|y', {seed}, a.src_osm_id, k))
    ) AS pt
  FROM alloc a, UNNEST(GENERATE_ARRAY(0, a.kmax - 1)) AS k
),

-- rejection sampling: เก็บเฉพาะจุดที่ตกในโพลิกอนจริง
-- (จุดที่ uniform ใน bbox แล้วผ่านเงื่อนไขนี้ จะ uniform บนพื้นที่โพลิกอนพอดี)
hits AS (
  SELECT src_osm_id, class_id, src_tag_value,
         ST_X(pt) AS longitude, ST_Y(pt) AS latitude
  FROM cands
  WHERE ST_CONTAINS(geom, pt)
),

-- ตัดจุดที่ตกพิกเซล S2 เดียวกัน (~110 m grid)
-- ถ้าไม่ทำ จุดคู่แฝดอาจแยกไป train กับ test แล้วทำให้ accuracy สูงเกินจริง (data leakage)
deduped AS (
  SELECT * FROM hits
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY class_id,
                 CAST(longitude * 1000 AS INT64),
                 CAST(latitude  * 1000 AS INT64)
    ORDER BY u01(FORMAT('%d|dedup|%t|%t', {seed}, longitude, latitude))
  ) = 1
),

-- เลือก {n_per_class} จุดต่อประเภท
picked AS (
  SELECT * FROM deduped
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY class_id
    ORDER BY u01(FORMAT('%d|pick|%t|%t', {seed}, longitude, latitude))
  ) <= {n_per_class}
)

SELECT
  ROW_NUMBER() OVER (ORDER BY class_id, longitude, latitude) AS point_id,
  class_id,
  CASE class_id WHEN 1 THEN 'water' WHEN 2 THEN 'urban'
                WHEN 3 THEN 'agriculture' WHEN 4 THEN 'trees' END AS class_name,
  longitude,
  latitude,
  src_osm_id,
  src_tag_value,
  -- คอลัมน์สำหรับแบ่ง train/test 70:30 (seed เดียวกัน)
  u01(FORMAT('%d|split|%d', {seed},
      ROW_NUMBER() OVER (ORDER BY class_id, longitude, latitude))) AS random,
  CURRENT_TIMESTAMP() AS created_at
FROM picked
