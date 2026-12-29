"""
d4.py - Deliverable 4: NHAI One / defect reports
    CRRI_PCI(IRC82-2023).xlsm, Defect Report_DHMS.xlsx, Inspection Sathi Format.xlsx,
    NSV Cracks_DHMS.xlsx, NSV NHAI ONE Format.xlsx  - each with its own layout

Run:    python main.py d4                       every survey that has a d4 folder
        python main.py d4 --upc N-08004-03001-HR  one survey
Expected headers: schemas/d4/<workbook>/<sheet>.csv
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))     # allows: python deliverables/d4.py ...

import settings
from nsv.excel import ExcelWorkbook
from nsv.log import get_logger
from nsv.matching import normalize_name
from nsv.pipeline import extract_everything, extract_unmatched_files, extract_image_folders, extract_workbook, find_workbooks
from nsv.run import Run

DELIVERABLE = "d4"
logger = get_logger("nsv.d4")


# =============================================================================
# WHAT to extract
# =============================================================================
CRRI_TABLE = {"columns": "A:Y"}     # A:Y = the PCI table; column AA holds the lane dropdown list (not data)

WORKBOOKS = {
    "crri_pci": {
        "file_keywords": ["pci"],
        "identify_any_sheet": True,
        "identify_by_sheets": ["HIGHWAYS(CRRI.PCI-PK)", "RURAL ROADS (CRRI.PCI-PK)", "MDR (CRRI.PCI-PK)", "UrbanRoads (CRRI.PCI-PK)"],
        "file_names": ["CRRI_PCI(IRC82-2023).xlsm"],
        "sheets": {
            "rural_roads": {"sheet_names": ["RURAL ROADS (CRRI.PCI-PK)"], **CRRI_TABLE, "optional": True},  # road class
            "mdr":         {"sheet_names": ["MDR (CRRI.PCI-PK)"], **CRRI_TABLE, "optional": True},          # sheets: only
            "urban_roads": {"sheet_names": ["UrbanRoads (CRRI.PCI-PK)"], **CRRI_TABLE, "optional": True},  # the road's class
            "highways":    {"sheet_names": ["HIGHWAYS(CRRI.PCI-PK)"], **CRRI_TABLE},
        },
    },
    "defect_report": {
        "file_names": ["Defect Report_DHMS.xlsx"],
        "sheets": {
            "data_sheet": {"sheet_names": ["Data Sheet"],
                           "header_row": 1, "header_rows": 3,
                           "info_rows": [3]},     # row 3 = allowed values ('Good/Poor', 'Rating (1-5)')
        },
    },
    "inspection_sathi": {
        "file_names": ["Inspection Sathi Format.xlsx"],
        "sheets": {
            "inspection_sathi": {"sheet_names": ["app_AUG_26_Comparison_as_per_CA"],
                                 "header_row": 1, "header_rows": 3},
        },
    },
    "nsv_cracks": {
        "file_names": ["NSV Cracks_DHMS.xlsx"],
        "sheets": {
            "cracks": {"sheet_names": ["Cracks"], "header_row": 1, "header_rows": 2},
        },
    },
    "nhai_one": {
        "file_names": ["NSV NHAI ONE Format.xlsx"],
        "sheets": {
            "potholes": {"sheet_names": ["Potholes"],
                         "header_row": 1, "header_rows": 2,
                         "info_rows": [2]},       # row 2 = field descriptions ('1 for Flexible, 2 for Rigid')
        },
    },
}


# Image folders inside the d4 folder, e.g. d4/pothole_images/L1/*.jpg.
# Crack images are not read (thousands per survey, OCR takes minutes): cracking is not pushed and its images are not
# uploaded. To read them again, add:  "crack_images": {"keywords": ["crack"], "required": False},
# A sub-folder whose name contains all keywords belongs to the group (any case / spaces / _ ignored).
# required False = optional: if it is not delivered, it is highlighted in the summary but nothing fails.
IMAGE_FOLDERS = {
    "pothole_images": {"keywords": ["pothole"], "required": False},
}

# Workbooks (keys of WORKBOOKS) that locate the images: lane lat/long per chainage + NSV Cracks run offsets.
IMAGE_LOCATION = {"defect_report": "defect_report", "sheet": "Data Sheet", "nsv_cracks": "nsv_cracks"}


# Only the named sheet is mandatory for new-format WFM.
for _key, _cfg in WORKBOOKS.items():
    _cfg["optional"] = _key != "defect_report"
    for _sheet, _scfg in _cfg["sheets"].items():
        _scfg["optional"] = (_key, _sheet) != ("defect_report", "data_sheet")


# =============================================================================
# D1: only the pavement type (RIS_DataTemplate.xlsx, sheet PavementType). Silver uses it when D4 has none.
# =============================================================================
D1_PAVEMENT = ["StartChainage", "EndChainage", "Direction", "PavementType"]


def save_d1_pavement(run):
    """The sheet as d4/d4_d1_pavement_type; no D1, no sheet or an unreadable file never stops the survey."""
    try:
        files = [f for f in settings.INPUT.list_files(run.survey.raw_path("d1"))
                 if f.lower().endswith((".xlsx", ".xlsm")) and "risdatatemplate" in normalize_name(f.rsplit("/", 1)[-1])
                 and not f.rsplit("/", 1)[-1].startswith("~$")]
        for path in sorted(files):
            wb = ExcelWorkbook(path.rsplit("/", 1)[-1], settings.INPUT.read_bytes(path))
            sheet = next((n for n in wb.sheet_names if normalize_name(n, False) == "pavementtype"), None)
            df = wb.read_table(sheet, {"header_row": 1}).to_frame() if sheet else None
            wb.close()
            if df is None or not set(D1_PAVEMENT) <= set(df.columns) or not df["PavementType"].notna().any():
                continue
            df = df[D1_PAVEMENT].astype("string")
            run.save_table(df, "d1", "pavement_type")
            logger.info(f"[d1] {path}: PavementType saved, {int(df['PavementType'].notna().sum())} of {len(df)} rows filled")
            return
        logger.info("[d1] no pavement type (RIS_DataTemplate.xlsx, sheet PavementType)")
    except Exception as e:                                   # noqa: BLE001 - optional input
        logger.warning(f"[d1] pavement type not read: {type(e).__name__}: {e}")


# =============================================================================
# HOW: the flow
# =============================================================================
def run(survey):
    run = Run(DELIVERABLE, survey)          # input: survey's raw folder, output: its bronze folder

    if settings.EXTRACT_ALL:
        extract_everything(run, run.input_folder)
        return run.finish()

    # ---- step 0: are the expected workbooks there? ----
    files = find_workbooks(run, run.input_folder, WORKBOOKS)
    if files is None:
        return run.finish(status="rejected_missing_workbook")

    # ---- block 1: CRRI PCI (4 road classes) ----
    extract_workbook(run, files, "crri_pci", WORKBOOKS, check_nulls=True)

    # ---- block 2: Defect Report (DHMS) ----
    extract_workbook(run, files, "defect_report", WORKBOOKS, check_nulls=True)

    # ---- block 3: Inspection Sathi ----
    extract_workbook(run, files, "inspection_sathi", WORKBOOKS, check_nulls=True)

    # ---- block 4: NSV Cracks (DHMS) ----
    extract_workbook(run, files, "nsv_cracks", WORKBOOKS, check_nulls=True)

    # ---- block 5: NHAI One potholes ----
    extract_workbook(run, files, "nhai_one", WORKBOOKS, check_nulls=True)

    # ---- block 6: survey images (optional folders) -> one row per image: OCR text + chainage + lat/long ----
    extract_image_folders(run, run.input_folder, IMAGE_FOLDERS, files, IMAGE_LOCATION)

    # ---- block 7: pavement type of D1, for a D4 without it ----
    save_d1_pavement(run)

    # ---- Excel files that are not in the config: every sheet saved as found ----
    extract_unmatched_files(run, check_nulls=True)

    return run.finish()


if __name__ == "__main__":                 # python deliverables/d4.py [--zone A ...] = python main.py d4 [...]
    from main import main
    sys.exit(main(["d4", *sys.argv[1:]]))
