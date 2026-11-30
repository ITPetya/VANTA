"""Catalogue of known lab parameters, grouped by field (level 3 data stays local).

The key is what gets stored; synonyms are the spellings seen in German reports (lower case,
longest match wins). ``plausible`` is a wide sanity range in the unit given: a value outside
is marked uncertain, never dropped. Sources: usual German lab report layouts and the
common reference units (DGKL / LOINC naming); the ranges are deliberately generous and
are not medical reference ranges. Only artificial data is used in tests.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Parameter:
    label: str
    unit: str
    # Plausible range for the value in ``unit``: outside is marked uncertain, not dropped.
    plausible: tuple[float, float]
    synonyms: tuple[str, ...]
    group: str = ""


GROUP_LABELS: dict[str, str] = {
    "blood_count": "Blutbild",
    "differential": "Differentialblutbild",
    "metabolism": "Zucker",
    "lipids": "Fette",
    "kidney": "Niere",
    "liver": "Leber und Bauchspeicheldrüse",
    "electrolytes": "Elektrolyte und Spurenelemente",
    "iron": "Eisenstoffwechsel",
    "thyroid": "Schilddrüse",
    "vitamins": "Vitamine",
    "inflammation": "Entzündung und Immunologie",
    "coagulation": "Gerinnung",
    "hormones": "Hormone",
    "heart": "Herz und Muskel",
    "urine": "Urin",
}

PARAMETERS: dict[str, Parameter] = {}


def _add(
    group: str,
    key: str,
    label: str,
    unit: str,
    low: float,
    high: float,
    *synonyms: str,
) -> None:
    assert key not in PARAMETERS, key  # noqa: S101 - catalogue consistency
    PARAMETERS[key] = Parameter(label, unit, (low, high), tuple(s.lower() for s in synonyms), group)


# Blood count
_g = "blood_count"
_add(_g, "hemoglobin", "Hämoglobin", "g/dL", 3, 25, "hämoglobin", "haemoglobin", "hb")
_add(_g, "hematocrit", "Hämatokrit", "%", 10, 70, "hämatokrit", "haematokrit", "hkt", "hct")
_add(_g, "erythrocytes", "Erythrozyten", "Mio/µL", 1, 9, "erythrozyten", "erys", "rbc", "ery")
_add(_g, "leukocytes", "Leukozyten", "Tsd/µL", 0.5, 100, "leukozyten", "leukos", "wbc", "leuko")
_add(
    _g,
    "platelets",
    "Thrombozyten",
    "Tsd/µL",
    10,
    1500,
    "thrombozyten",
    "thrombos",
    "plt",
    "thrombo",
)
_add(_g, "mcv", "MCV", "fL", 50, 150, "mcv")
_add(_g, "mch", "MCH", "pg", 10, 50, "mch")
_add(_g, "mchc", "MCHC", "g/dL", 20, 45, "mchc")
_add(_g, "rdw", "RDW", "%", 5, 40, "rdw-cv", "rdw")
_add(_g, "mpv", "MPV", "fL", 3, 20, "mpv", "mittleres thrombozytenvolumen")
_add(_g, "reticulocytes", "Retikulozyten", "%", 0.05, 20, "retikulozyten", "retis")
_add(_g, "esr", "BSG (1 h)", "mm/h", 0, 150, "bsg", "blutsenkung", "senkungsgeschwindigkeit")

# Differential blood count: relative (%) and absolute (Tsd/µL). A line with the absolute
# unit under the relative name is switched to the absolute parameter (see lab_parser).
_g = "differential"
for _key, _name, _syn in (
    ("neutrophils", "Neutrophile", ("neutrophile", "neutrophile granulozyten", "neutros")),
    ("lymphocytes", "Lymphozyten", ("lymphozyten", "lymphos")),
    ("monocytes", "Monozyten", ("monozyten", "monos")),
    ("eosinophils", "Eosinophile", ("eosinophile", "eosinophile granulozyten", "eos")),
    ("basophils", "Basophile", ("basophile", "basophile granulozyten", "baso")),
):
    _add(_g, f"{_key}_pct", f"{_name} (relativ)", "%", 0, 100, *_syn)
    _add(
        _g,
        f"{_key}_abs",
        f"{_name} (absolut)",
        "Tsd/µL",
        0,
        100,
        *(f"{s} absolut" for s in _syn),
        *(f"{s} abs." for s in _syn),
    )
_add(
    _g, "band_neutrophils_pct", "Stabkernige", "%", 0, 50, "stabkernige", "stabkernige neutrophile"
)
_add(
    _g,
    "immature_granulocytes_pct",
    "Unreife Granulozyten",
    "%",
    0,
    30,
    "unreife granulozyten",
    "ig",
)

# Sugar metabolism
_g = "metabolism"
_add(
    _g,
    "glucose",
    "Glukose",
    "mg/dL",
    20,
    800,
    "glukose nüchtern",
    "glukose",
    "glucose",
    "blutzucker",
)
_add(_g, "hba1c", "HbA1c", "%", 3, 20, "hba1c", "hb a1c", "glykohämoglobin")
_add(_g, "hba1c_ifcc", "HbA1c (IFCC)", "mmol/mol", 10, 200, "hba1c ifcc", "hba1c (ifcc)")
_add(_g, "insulin", "Insulin", "µIU/mL", 0.1, 500, "insulin", "insulin nüchtern")
_add(_g, "c_peptide", "C-Peptid", "ng/mL", 0.05, 20, "c-peptid", "c peptid")
_add(_g, "fructosamine", "Fructosamin", "µmol/L", 100, 800, "fructosamin")

# Lipids
_g = "lipids"
_add(
    _g,
    "cholesterol_total",
    "Cholesterin gesamt",
    "mg/dL",
    50,
    600,
    "cholesterin gesamt",
    "gesamtcholesterin",
    "gesamt-cholesterin",
    "cholesterin",
)
_add(_g, "ldl", "LDL-Cholesterin", "mg/dL", 10, 500, "ldl-cholesterin", "ldl cholesterin", "ldl")
_add(_g, "hdl", "HDL-Cholesterin", "mg/dL", 5, 200, "hdl-cholesterin", "hdl cholesterin", "hdl")
_add(_g, "triglycerides", "Triglyceride", "mg/dL", 10, 3000, "triglyceride", "triglyzeride")
_add(_g, "non_hdl", "Non-HDL-Cholesterin", "mg/dL", 20, 600, "non-hdl-cholesterin", "non-hdl")
_add(_g, "vldl", "VLDL-Cholesterin", "mg/dL", 1, 200, "vldl-cholesterin", "vldl")
_add(
    _g,
    "lipoprotein_a",
    "Lipoprotein (a)",
    "mg/dL",
    0.5,
    500,
    "lipoprotein (a)",
    "lp(a)",
    "lipoprotein a",
)
_add(_g, "apob", "Apolipoprotein B", "mg/dL", 10, 300, "apolipoprotein b", "apo b")
_add(_g, "apoa1", "Apolipoprotein A1", "mg/dL", 20, 300, "apolipoprotein a1", "apo a1")

# Kidney
_g = "kidney"
_add(_g, "creatinine", "Kreatinin", "mg/dL", 0.1, 15, "kreatinin", "creatinin")
_add(
    _g,
    "egfr",
    "eGFR",
    "mL/min/1,73m²",
    3,
    200,
    "egfr",
    "gfr",
    "glomeruläre filtrationsrate",
)
_add(_g, "urea", "Harnstoff", "mg/dL", 3, 300, "harnstoff", "urea")
_add(_g, "urea_nitrogen", "Harnstoff-Stickstoff", "mg/dL", 1, 150, "harnstoff-stickstoff", "bun")
_add(_g, "uric_acid", "Harnsäure", "mg/dL", 0.5, 20, "harnsäure", "urat")
_add(_g, "cystatin_c", "Cystatin C", "mg/L", 0.2, 10, "cystatin c", "cystatin-c")

# Liver and pancreas
_g = "liver"
_add(_g, "alt", "GPT (ALT)", "U/L", 1, 3000, "gpt (alt)", "gpt", "alt", "alat")
_add(_g, "ast", "GOT (AST)", "U/L", 1, 3000, "got (ast)", "got", "ast", "asat")
_add(_g, "ggt", "GGT", "U/L", 1, 3000, "gamma-gt", "γ-gt", "ggt", "gamma gt")
_add(_g, "alp", "Alkalische Phosphatase", "U/L", 5, 2000, "alkalische phosphatase", "alp")
_add(
    _g,
    "bilirubin",
    "Bilirubin gesamt",
    "mg/dL",
    0.05,
    40,
    "bilirubin gesamt",
    "gesamtbilirubin",
    "bilirubin",
)
_add(
    _g,
    "bilirubin_direct",
    "Bilirubin direkt",
    "mg/dL",
    0.01,
    30,
    "bilirubin direkt",
    "direktes bilirubin",
)
_add(_g, "ldh", "LDH", "U/L", 20, 5000, "laktatdehydrogenase", "ldh")
_add(_g, "albumin", "Albumin", "g/dL", 1, 7, "albumin im serum", "albumin")
_add(
    _g,
    "total_protein",
    "Gesamteiweiß",
    "g/dL",
    2,
    12,
    "gesamteiweiß",
    "gesamteiweiss",
    "gesamtprotein",
    "protein gesamt",
)
_add(_g, "cholinesterase", "Cholinesterase", "U/L", 500, 30000, "cholinesterase", "che")
_add(_g, "lipase", "Lipase", "U/L", 1, 5000, "lipase")
_add(_g, "amylase", "Amylase", "U/L", 1, 5000, "pankreas-amylase", "amylase")
_add(_g, "ammonia", "Ammoniak", "µmol/L", 5, 500, "ammoniak")

# Electrolytes and trace elements
_g = "electrolytes"
_add(_g, "sodium", "Natrium", "mmol/L", 100, 180, "natrium", "na")
_add(_g, "potassium", "Kalium", "mmol/L", 1.5, 9, "kalium", "k")
_add(_g, "calcium", "Calcium", "mmol/L", 0.5, 5, "calcium", "kalzium")
_add(
    _g,
    "calcium_ionized",
    "Calcium ionisiert",
    "mmol/L",
    0.3,
    3,
    "calcium ionisiert",
    "ionisiertes calcium",
)
_add(_g, "magnesium", "Magnesium", "mmol/L", 0.2, 3, "magnesium")
_add(_g, "chloride", "Chlorid", "mmol/L", 70, 140, "chlorid", "cl")
_add(
    _g, "phosphate", "Phosphat", "mmol/L", 0.2, 5, "anorganisches phosphat", "phosphat", "phosphor"
)
_add(_g, "bicarbonate", "Bicarbonat", "mmol/L", 5, 50, "bicarbonat", "hydrogencarbonat", "hco3")
_add(_g, "zinc", "Zink", "µg/dL", 10, 400, "zink")
_add(_g, "copper", "Kupfer", "µg/dL", 10, 400, "kupfer")
_add(_g, "selenium", "Selen", "µg/L", 10, 400, "selen")
_add(_g, "osmolality", "Osmolalität", "mosm/kg", 200, 400, "osmolalität", "osmolalitaet")
_add(_g, "lactate", "Laktat", "mmol/L", 0.1, 30, "laktat", "lactat")

# Iron metabolism
_g = "iron"
_add(_g, "iron", "Eisen", "µg/dL", 5, 500, "eisen", "fe")
_add(_g, "ferritin", "Ferritin", "ng/mL", 1, 5000, "ferritin")
_add(
    _g,
    "transferrin_saturation",
    "Transferrinsättigung",
    "%",
    1,
    100,
    "transferrinsättigung",
    "transferrin-sättigung",
)
_add(_g, "transferrin", "Transferrin", "mg/dL", 50, 700, "transferrin")
_add(_g, "tibc", "Eisenbindungskapazität", "µg/dL", 100, 800, "eisenbindungskapazität", "tibc")
_add(_g, "haptoglobin", "Haptoglobin", "mg/dL", 1, 500, "haptoglobin")

# Thyroid
_g = "thyroid"
_add(_g, "tsh", "TSH", "mIU/L", 0.001, 150, "tsh basal", "tsh")
_add(_g, "ft4", "fT4", "ng/dL", 0.1, 10, "freies thyroxin", "ft4", "f-t4")
_add(_g, "ft3", "fT3", "pg/mL", 0.5, 20, "freies trijodthyronin", "ft3", "f-t3")
_add(_g, "tpo_ab", "TPO-Antikörper", "IU/mL", 0, 5000, "tpo-antikörper", "tpo-ak", "anti-tpo")
_add(
    _g, "tg_ab", "Thyreoglobulin-Antikörper", "IU/mL", 0, 5000, "tg-antikörper", "tg-ak", "anti-tg"
)

# Vitamins
_g = "vitamins"
_add(
    _g,
    "vitamin_d",
    "25-OH-Vitamin D",
    "ng/mL",
    1,
    200,
    "25-oh-vitamin d",
    "25-oh vitamin d",
    "vitamin d",
)
_add(
    _g,
    "vitamin_b12",
    "Vitamin B12",
    "pg/mL",
    50,
    3000,
    "vitamin b12",
    "cobalamin",
    "holotranscobalamin",
)
_add(_g, "folate", "Folsäure", "ng/mL", 0.5, 100, "folsäure", "folat")
_add(_g, "vitamin_b6", "Vitamin B6", "µg/L", 1, 500, "vitamin b6", "pyridoxal-5-phosphat")
_add(_g, "vitamin_a", "Vitamin A", "µg/L", 50, 3000, "vitamin a", "retinol")
_add(_g, "vitamin_e", "Vitamin E", "mg/L", 1, 100, "vitamin e", "alpha-tocopherol")
_add(_g, "vitamin_c", "Vitamin C", "mg/L", 0.1, 50, "vitamin c", "ascorbinsäure")
_add(_g, "homocysteine", "Homocystein", "µmol/L", 1, 200, "homocystein")

# Inflammation and immunology
_g = "inflammation"
_add(_g, "crp", "CRP", "mg/L", 0.01, 500, "c-reaktives protein", "crp")
_add(_g, "crp_hs", "hs-CRP", "mg/L", 0.01, 100, "hs-crp", "hscrp", "crp hochsensitiv")
_add(_g, "procalcitonin", "Procalcitonin", "ng/mL", 0.01, 500, "procalcitonin", "pct")
_add(_g, "il6", "Interleukin-6", "pg/mL", 0.1, 5000, "interleukin-6", "il-6")
_add(_g, "ige", "Gesamt-IgE", "kU/L", 0.5, 20000, "gesamt-ige", "ige gesamt", "ige")
_add(_g, "igg", "IgG", "g/L", 0.5, 50, "immunglobulin g", "igg")
_add(_g, "iga", "IgA", "g/L", 0.05, 20, "immunglobulin a", "iga")
_add(_g, "igm", "IgM", "g/L", 0.05, 20, "immunglobulin m", "igm")
_add(_g, "rheumatoid_factor", "Rheumafaktor", "IU/mL", 0, 5000, "rheumafaktor", "rf")

# Coagulation
_g = "coagulation"
_add(_g, "quick", "Quick", "%", 5, 200, "quick-wert", "quick", "thromboplastinzeit")
_add(_g, "inr", "INR", "INR", 0.3, 10, "inr")
_add(_g, "ptt", "PTT", "s", 10, 200, "aptt", "ptt")
_add(_g, "thrombin_time", "Thrombinzeit", "s", 5, 100, "thrombinzeit")
_add(_g, "fibrinogen", "Fibrinogen", "mg/dL", 50, 1500, "fibrinogen")
_add(_g, "d_dimer", "D-Dimere", "mg/L", 0.01, 100, "d-dimere", "d-dimer")
_add(_g, "antithrombin", "Antithrombin", "%", 10, 200, "antithrombin", "at iii", "antithrombin iii")

# Hormones
_g = "hormones"
_add(_g, "testosterone", "Testosteron", "ng/mL", 0.01, 30, "testosteron gesamt", "testosteron")
_add(_g, "shbg", "SHBG", "nmol/L", 1, 400, "shbg")
_add(_g, "estradiol", "Estradiol", "pg/mL", 1, 5000, "estradiol", "östradiol", "oestradiol", "e2")
_add(_g, "progesterone", "Progesteron", "ng/mL", 0.05, 200, "progesteron")
_add(_g, "lh", "LH", "mIU/mL", 0.1, 200, "luteinisierendes hormon", "lh")
_add(_g, "fsh", "FSH", "mIU/mL", 0.1, 200, "follikelstimulierendes hormon", "fsh")
_add(_g, "prolactin", "Prolaktin", "ng/mL", 0.5, 500, "prolaktin", "prolactin")
_add(_g, "cortisol", "Cortisol", "µg/dL", 0.5, 100, "cortisol", "kortisol")
_add(_g, "dhea_s", "DHEA-S", "µg/dL", 1, 1500, "dhea-s", "dhea-sulfat", "dheas")
_add(_g, "igf1", "IGF-1", "ng/mL", 10, 1000, "igf-1", "igf1", "somatomedin c")
_add(_g, "pth", "Parathormon", "pg/mL", 1, 2000, "parathormon", "pth intakt", "pth")
_add(_g, "psa", "PSA", "ng/mL", 0.01, 500, "psa gesamt", "psa")

# Heart and muscle
_g = "heart"
_add(_g, "ck", "Kreatinkinase", "U/L", 1, 20000, "kreatinkinase", "ck gesamt", "ck")
_add(_g, "ck_mb", "CK-MB", "U/L", 1, 2000, "ck-mb")
_add(_g, "troponin", "Troponin T", "ng/L", 0.5, 50000, "troponin t hs", "troponin t", "troponin")
_add(_g, "nt_probnp", "NT-proBNP", "pg/mL", 5, 100000, "nt-probnp", "nt-pro-bnp")
_add(_g, "myoglobin", "Myoglobin", "µg/L", 5, 10000, "myoglobin")

# Urine
_g = "urine"
_add(_g, "urine_ph", "Urin pH", "pH", 3, 10, "ph-wert", "ph")
_add(_g, "urine_glucose", "Glukose im Urin", "mg/dL", 0, 5000, "glukose im urin", "glukose (urin)")
_add(
    _g,
    "urine_albumin",
    "Albumin im Urin",
    "mg/L",
    0,
    10000,
    "albumin im urin",
    "albumin (urin)",
    "mikroalbumin",
)
_add(
    _g,
    "urine_creatinine",
    "Kreatinin im Urin",
    "mg/dL",
    1,
    500,
    "kreatinin im urin",
    "kreatinin (urin)",
)
_add(
    _g,
    "urine_albumin_creatinine",
    "Albumin/Kreatinin-Quotient",
    "mg/g",
    0,
    10000,
    "albumin/kreatinin-quotient",
    "albumin-kreatinin-quotient",
    "albumin/kreatinin",
)
_add(_g, "urine_protein", "Eiweiß im Urin", "mg/dL", 0, 5000, "eiweiß im urin", "protein im urin")

# Pairs: relative and absolute differential count, for switching by unit.
UNIT_SWITCH: dict[str, str] = {}
for _key in ("neutrophils", "lymphocytes", "monocytes", "eosinophils", "basophils"):
    UNIT_SWITCH[f"{_key}_pct"] = f"{_key}_abs"
    UNIT_SWITCH[f"{_key}_abs"] = f"{_key}_pct"
