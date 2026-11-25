import asyncio
import glob
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
os.chdir(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.database import get_supabase
from core.storage import upload_to_supabase

NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}

FILE_TO_BARANGAY = {
    "Batuan.xlsx": "Batuan",
    "Cambooc.xlsx": "Cambooc",
    "Combado.xlsx": "Combado",
    "Hantag.xlsx": "Hantag",
    "Malapoc Norte.xlsx": "Malapoc Norte",
    "Malapoc Sur.xlsx": "Malapoc Sur",
    "Matin_ao.xlsx": "Matin-ao",
    "Rizal.xlsx": "Rizal",
    "San Isidro.xlsx": "San Isidro",
    "Tagnipa.xlsx": "Tagnipa",
}

CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def col_to_idx(col_str: str) -> int:
    idx = 0
    for ch in col_str:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
    return idx - 1


def norm(s: str) -> str:
    return " ".join((s or "").strip().lower().split())


def safe_filename(name: str) -> str:
    import unicodedata
    ascii_str = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", ascii_str)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_.")
    return cleaned[:80] or "water_source"


def parse_xlsx_with_eff_row(filepath: str):
    with zipfile.ZipFile(filepath, "r") as z:
        shared_strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            ss_root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in ss_root.findall("main:si", NS):
                texts = [t.text or "" for t in si.findall(".//main:t", NS)]
                shared_strings.append("".join(texts))

        wb_root = ET.fromstring(z.read("xl/workbook.xml"))
        wb_rels_root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        wb_rels = {rel.attrib["Id"]: rel.attrib["Target"] for rel in wb_rels_root.findall("rel:Relationship", NS)}

        results = []
        for sheet in wb_root.findall(".//main:sheet", NS):
            sheet_name = sheet.attrib["name"]
            rid = sheet.attrib[f"{{{NS['r']}}}id"]
            sheet_path = wb_rels[rid]
            if not sheet_path.startswith("xl/"):
                sheet_path = "xl/" + sheet_path.lstrip("/")

            sheet_root = ET.fromstring(z.read(sheet_path))
            rows_data = {}
            row_heights = {}
            for row_el in sheet_root.findall(".//main:row", NS):
                r_idx = int(row_el.attrib["r"])
                ht = float(row_el.attrib.get("ht", 15.0))
                row_heights[r_idx] = int(ht * 12700)
                row_cells = {}
                for c_el in row_el.findall("main:c", NS):
                    ref = c_el.attrib["r"]
                    col_letters = "".join(ch for ch in ref if ch.isalpha())
                    c_idx = col_to_idx(col_letters)
                    c_type = c_el.attrib.get("t")
                    v_el = c_el.find("main:v", NS)
                    is_el = c_el.find("main:is", NS)
                    val = None
                    if c_type == "s" and v_el is not None and v_el.text is not None:
                        val = shared_strings[int(v_el.text)]
                    elif c_type == "inlineStr" and is_el is not None:
                        val = "".join(t.text or "" for t in is_el.findall(".//main:t", NS))
                    elif v_el is not None and v_el.text is not None:
                        val = v_el.text
                    row_cells[c_idx] = val
                rows_data[r_idx] = row_cells

            sheet_dir = os.path.dirname(sheet_path)
            sheet_base = os.path.basename(sheet_path)
            sheet_rels_path = f"{sheet_dir}/_rels/{sheet_base}.rels"
            images_by_row = {}
            if sheet_rels_path in z.namelist():
                srels_root = ET.fromstring(z.read(sheet_rels_path))
                for rel in srels_root.findall("rel:Relationship", NS):
                    if "drawing" in rel.attrib["Type"]:
                        drw_target = rel.attrib["Target"]
                        drw_path = os.path.normpath(os.path.join(sheet_dir, drw_target)).replace("\\", "/")
                        drw_dir = os.path.dirname(drw_path)
                        drw_base = os.path.basename(drw_path)
                        drw_rels_path = f"{drw_dir}/_rels/{drw_base}.rels"
                        drw_rels = {}
                        if drw_rels_path in z.namelist():
                            drels_root = ET.fromstring(z.read(drw_rels_path))
                            for drel in drels_root.findall("rel:Relationship", NS):
                                media_target = drel.attrib["Target"]
                                media_path = os.path.normpath(os.path.join(drw_dir, media_target)).replace("\\", "/")
                                drw_rels[drel.attrib["Id"]] = media_path
                        if drw_path in z.namelist():
                            drw_root = ET.fromstring(z.read(drw_path))
                            for anchor_tag in ["twoCellAnchor", "oneCellAnchor"]:
                                for anc in drw_root.findall(f"xdr:{anchor_tag}", NS):
                                    from_el = anc.find("xdr:from", NS)
                                    blip_el = anc.find(".//a:blip", NS)
                                    if from_el is not None and blip_el is not None:
                                        r1 = int(from_el.find("xdr:row", NS).text) + 1
                                        r1_off = int(from_el.find("xdr:rowOff", NS).text)
                                        c_zero = int(from_el.find("xdr:col", NS).text)
                                        r_ht = row_heights.get(r1, 0)
                                        eff_row = r1 + 1 if (r_ht > 0 and r1_off >= 0.8 * r_ht) else r1
                                        embed_id = blip_el.attrib.get(f"{{{NS['r']}}}embed")
                                        media_path = drw_rels.get(embed_id)
                                        images_by_row.setdefault(eff_row, []).append((c_zero, media_path))

            results.append((sheet_name, rows_data, images_by_row))
        return results


async def main():
    water_sources_dir = r"c:\Users\johnk\Documents\Capstone\Water_Sources"
    extracted_root = os.path.join(water_sources_dir, "extracted_images")
    os.makedirs(extracted_root, exist_ok=True)

    sb = get_supabase()
    db_rows = sb.table("water_locations").select("*").execute().data
    by_brgy = {}
    for r in db_rows:
        b = (r.get("barangay") or "").strip()
        by_brgy.setdefault(b.lower(), []).append(r)

    matched_db_ids = set()
    updated_count = 0
    extracted_files_count = 0

    for f in sorted(glob.glob(os.path.join(water_sources_dir, "*.xlsx"))):
        fname = os.path.basename(f)
        if fname not in FILE_TO_BARANGAY:
            continue
        brgy = FILE_TO_BARANGAY[fname]
        brgy_out_dir = os.path.join(extracted_root, brgy)
        os.makedirs(brgy_out_dir, exist_ok=True)

        candidates = by_brgy.get(brgy.lower(), [])
        sheets = parse_xlsx_with_eff_row(f)

        with zipfile.ZipFile(f, "r") as z:
            for sheet_name, rows_data, images_by_row in sheets:
                all_r = sorted(set(rows_data.keys()) | set(images_by_row.keys()))
                for r in all_r:
                    if r == 1:
                        continue
                    cells = rows_data.get(r, {})
                    imgs = images_by_row.get(r, [])
                    if not cells and not imgs:
                        continue

                    header = rows_data.get(1, {})
                    full_name = None
                    lat = None
                    lon = None
                    for c_idx, h_val in header.items():
                        h_norm = norm(str(h_val))
                        if "name" in h_norm or "source" in h_norm or "location" in h_norm:
                            full_name = cells.get(c_idx)
                        elif "lat" in h_norm:
                            lat = cells.get(c_idx)
                        elif "lon" in h_norm:
                            lon = cells.get(c_idx)
                    if full_name is None:
                        full_name = cells.get(3)
                    if lat is None:
                        lat = cells.get(1)
                    if lon is None:
                        lon = cells.get(2)
                    if not full_name and not imgs:
                        continue

                    best = None
                    fn_norm = norm(str(full_name or ""))
                    try:
                        lat_f = float(lat) if lat is not None else None
                        lon_f = float(lon) if lon is not None else None
                    except Exception:
                        lat_f, lon_f = None, None

                    for cand in candidates:
                        if cand["id"] in matched_db_ids:
                            continue
                        c_name = norm(cand.get("full_name"))
                        c_lat = cand.get("latitude")
                        c_lon = cand.get("longitude")
                        coord_match = (
                            lat_f is not None
                            and lon_f is not None
                            and c_lat is not None
                            and c_lon is not None
                            and abs(lat_f - float(c_lat)) < 1e-5
                            and abs(lon_f - float(c_lon)) < 1e-5
                        )
                        if c_name == fn_norm and coord_match:
                            best = cand
                            break
                    if not best:
                        for cand in candidates:
                            if cand["id"] in matched_db_ids:
                                continue
                            if norm(cand.get("full_name")) == fn_norm and fn_norm:
                                best = cand
                                break
                    if not best and lat_f is not None and lon_f is not None:
                        for cand in candidates:
                            if cand["id"] in matched_db_ids:
                                continue
                            c_lat = cand.get("latitude")
                            c_lon = cand.get("longitude")
                            if c_lat is not None and c_lon is not None:
                                if abs(lat_f - float(c_lat)) < 1e-5 and abs(lon_f - float(c_lon)) < 1e-5:
                                    best = cand
                                    break
                    if not best and fn_norm:
                        for cand in candidates:
                            if cand["id"] in matched_db_ids:
                                continue
                            c_name = norm(cand.get("full_name"))
                            if fn_norm in c_name or c_name in fn_norm:
                                best = cand
                                break

                    if not best or not imgs:
                        continue

                    matched_db_ids.add(best["id"])

                    # Reverse order if multiple images so top-most in drawing XML is first
                    media_paths = [m for _, m in reversed(imgs) if m and m in z.namelist()]
                    # Deduplicate while preserving order
                    seen_m = set()
                    unique_media_paths = []
                    for mp in media_paths:
                        if mp not in seen_m:
                            seen_m.add(mp)
                            unique_media_paths.append(mp)

                    uploaded_urls = []
                    base_label = safe_filename(best["full_name"])
                    already_has_url = bool(best.get("image_url"))

                    for idx_m, mp in enumerate(unique_media_paths):
                        ext = os.path.splitext(mp)[1].lower() or ".jpg"
                        content_type = CONTENT_TYPES.get(ext, "image/jpeg")
                        img_bytes = z.read(mp)

                        suffix = f"_{idx_m + 1}" if len(unique_media_paths) > 1 else ""
                        local_filename = f"{base_label}{suffix}{ext}"
                        local_filepath = os.path.join(brgy_out_dir, local_filename)
                        with open(local_filepath, "wb") as out_f:
                            out_f.write(img_bytes)
                        extracted_files_count += 1

                        if not already_has_url:
                            upload_name = f"{safe_filename(brgy)}_{base_label}{suffix}{ext}"
                            pub_url = await upload_to_supabase(img_bytes, upload_name, content_type)
                            uploaded_urls.append(pub_url)

                    if already_has_url:
                        updated_count += 1
                        print(f"[{updated_count:3d}/118] Already synced '{best['full_name']}' ({brgy}) -> {best['image_url']}")
                    elif uploaded_urls:
                        final_image_url = uploaded_urls[0] if len(uploaded_urls) == 1 else json.dumps(uploaded_urls)
                        sb.table("water_locations").update({"image_url": final_image_url}).eq("id", best["id"]).execute()
                        updated_count += 1
                        print(f"[{updated_count:3d}/118] Updated '{best['full_name']}' ({brgy}) -> {final_image_url}")

    print(f"\nDone! Extracted {extracted_files_count} image files to '{extracted_root}' and updated {updated_count} water sources in Supabase.")


if __name__ == "__main__":
    asyncio.run(main())
