"""Catalogue of known lab parameters (names, usual unit, plausible range, spellings).

Sources: the names, abbreviations and units usual in German lab reports (the German long
names of LOINC and the nomenclature of the German lab societies). The plausible ranges are
wide sanity bounds for a value in the given unit, deliberately NOT reference ranges: a value
outside is only marked uncertain (probably a misread digit or a different unit), never
dropped or judged. The real reference range always comes from the report itself.

No patient data is used anywhere here. New parameters or spellings are added in the group
they belong to; the key is what gets stored, so never rename a key.

Several parameters may share a spelling when they differ in the unit (percent and absolute
value of a white blood cell, HbA1c in % and in mmol/mol): the unit in the report decides.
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


def _p(label: str, unit: str, low: float, high: float, *synonyms: str) -> Parameter:
    return Parameter(label, unit, (low, high), synonyms)


def _group(name: str, members: dict[str, Parameter]) -> dict[str, Parameter]:
    return {
        key: Parameter(p.label, p.unit, p.plausible, p.synonyms, name) for key, p in members.items()
    }


_BLOOD_COUNT = _group(
    "Blutbild",
    {
        "hemoglobin": _p("Hämoglobin", "g/dL", 3, 25, "hämoglobin", "haemoglobin", "hb"),
        "hematocrit": _p("Hämatokrit", "%", 10, 70, "hämatokrit", "haematokrit", "hkt", "hct"),
        "erythrocytes": _p("Erythrozyten", "Mio/µL", 1, 9, "erythrozyten", "erys", "rbc", "ery"),
        "leukocytes": _p("Leukozyten", "Tsd/µL", 0.5, 100, "leukozyten", "leukos", "wbc", "leuko"),
        "platelets": _p(
            "Thrombozyten", "Tsd/µL", 10, 1500, "thrombozyten", "thrombos", "plt", "thrombo"
        ),
        "mcv": _p("MCV", "fL", 50, 150, "mcv"),
        "mch": _p("MCH", "pg", 10, 50, "mch"),
        "mchc": _p("MCHC", "g/dL", 20, 45, "mchc"),
        "rdw": _p("RDW", "%", 5, 40, "rdw-cv", "rdw-sd", "rdw"),
        "mpv": _p("MPV", "fL", 3, 20, "mpv", "mittleres thrombozytenvolumen"),
        "reticulocytes": _p("Retikulozyten", "%", 0.05, 30, "retikulozyten", "retis"),
        "reticulocytes_abs": _p(
            "Retikulozyten absolut", "Tsd/µL", 1, 800, "retikulozyten absolut", "retikulozyten abs"
        ),
    },
)

_DIFFERENTIAL = _group(
    "Differentialblutbild",
    {
        "neutrophils_pct": _p(
            "Neutrophile Granulozyten %",
            "%",
            0,
            100,
            "neutrophile granulozyten",
            "neutrophile",
            "neutrophil",
            "segmentkernige",
            "neut",
        ),
        "neutrophils_abs": _p(
            "Neutrophile Granulozyten absolut",
            "Tsd/µL",
            0,
            60,
            "neutrophile granulozyten",
            "neutrophile",
            "neutrophil",
            "segmentkernige",
            "neut",
        ),
        "lymphocytes_pct": _p(
            "Lymphozyten %", "%", 0, 100, "lymphozyten", "lymphos", "lymph", "lym"
        ),
        "lymphocytes_abs": _p(
            "Lymphozyten absolut", "Tsd/µL", 0, 60, "lymphozyten", "lymphos", "lymph", "lym"
        ),
        "monocytes_pct": _p("Monozyten %", "%", 0, 100, "monozyten", "mono"),
        "monocytes_abs": _p("Monozyten absolut", "Tsd/µL", 0, 30, "monozyten", "mono"),
        "eosinophils_pct": _p(
            "Eosinophile Granulozyten %",
            "%",
            0,
            100,
            "eosinophile granulozyten",
            "eosinophile",
            "eosinophil",
            "eos",
        ),
        "eosinophils_abs": _p(
            "Eosinophile Granulozyten absolut",
            "Tsd/µL",
            0,
            30,
            "eosinophile granulozyten",
            "eosinophile",
            "eosinophil",
            "eos",
        ),
        "basophils_pct": _p(
            "Basophile Granulozyten %",
            "%",
            0,
            100,
            "basophile granulozyten",
            "basophile",
            "basophil",
            "baso",
        ),
        "basophils_abs": _p(
            "Basophile Granulozyten absolut",
            "Tsd/µL",
            0,
            10,
            "basophile granulozyten",
            "basophile",
            "basophil",
            "baso",
        ),
        "band_neutrophils_pct": _p(
            "Stabkernige %", "%", 0, 100, "stabkernige granulozyten", "stabkernige", "stabkernig"
        ),
        "immature_granulocytes_pct": _p(
            "Unreife Granulozyten %", "%", 0, 100, "unreife granulozyten", "ig"
        ),
    },
)

_ELECTROLYTES = _group(
    "Elektrolyte",
    {
        "sodium": _p("Natrium", "mmol/L", 100, 180, "natrium", "na"),
        "potassium": _p("Kalium", "mmol/L", 1.5, 9, "kalium", "k"),
        "calcium": _p("Calcium", "mmol/L", 0.5, 5, "calcium", "kalzium"),
        "calcium_ionized": _p(
            "Calcium ionisiert", "mmol/L", 0.3, 3, "calcium ionisiert", "ionisiertes calcium"
        ),
        "magnesium": _p("Magnesium", "mmol/L", 0.2, 3, "magnesium"),
        "chloride": _p("Chlorid", "mmol/L", 70, 130, "chlorid", "cl"),
        "phosphate": _p(
            "Phosphat", "mmol/L", 0.2, 5, "anorganisches phosphat", "phosphat", "phosphor"
        ),
        "bicarbonate": _p(
            "Bicarbonat", "mmol/L", 5, 50, "standard-bicarbonat", "bicarbonat", "hco3"
        ),
        "osmolality": _p("Osmolalität", "mOsm/kg", 200, 450, "osmolalität", "osmolalitaet"),
        "lactate": _p("Laktat", "mmol/L", 0.1, 30, "laktat", "lactat"),
    },
)

_KIDNEY = _group(
    "Niere",
    {
        "creatinine": _p("Kreatinin", "mg/dL", 0.1, 15, "kreatinin", "creatinin"),
        "egfr": _p(
            "eGFR",
            "mL/min/1,73m²",
            3,
            200,
            "egfr",
            "gfr",
            "glomeruläre filtrationsrate",
        ),
        "cystatin_c": _p("Cystatin C", "mg/L", 0.1, 10, "cystatin c", "cystatin-c"),
        "urea": _p("Harnstoff", "mg/dL", 3, 300, "harnstoff", "urea"),
        "uric_acid": _p("Harnsäure", "mg/dL", 0.5, 20, "harnsäure", "urat"),
    },
)

_LIVER = _group(
    "Leber und Pankreas",
    {
        "alt": _p("GPT (ALT)", "U/L", 1, 3000, "gpt (alt)", "gpt", "alt", "alat"),
        "ast": _p("GOT (AST)", "U/L", 1, 3000, "got (ast)", "got", "ast", "asat"),
        "ggt": _p("GGT", "U/L", 1, 3000, "gamma-gt", "γ-gt", "ggt", "gamma gt"),
        "alp": _p("Alkalische Phosphatase", "U/L", 5, 2000, "alkalische phosphatase", "alp", "ap"),
        "bilirubin": _p(
            "Bilirubin gesamt",
            "mg/dL",
            0.05,
            40,
            "bilirubin gesamt",
            "gesamtbilirubin",
            "bilirubin",
        ),
        "bilirubin_direct": _p(
            "Bilirubin direkt",
            "mg/dL",
            0.01,
            30,
            "bilirubin direkt",
            "direktes bilirubin",
            "konjugiertes bilirubin",
        ),
        "ldh": _p("LDH", "U/L", 20, 5000, "laktatdehydrogenase", "ldh"),
        "cholinesterase": _p("Cholinesterase", "U/L", 500, 30000, "cholinesterase", "che"),
        "albumin": _p("Albumin", "g/dL", 1, 8, "albumin im serum", "albumin"),
        "total_protein": _p(
            "Gesamteiweiß",
            "g/dL",
            2,
            12,
            "gesamteiweiß",
            "gesamteiweiss",
            "gesamt-eiweiß",
            "eiweiß gesamt",
            "protein gesamt",
            "gesamtprotein",
        ),
        "amylase": _p("Amylase", "U/L", 1, 3000, "pankreas-amylase", "amylase"),
        "lipase": _p("Lipase", "U/L", 1, 5000, "lipase"),
        "ammonia": _p("Ammoniak", "µg/dL", 5, 1000, "ammoniak", "nh3"),
    },
)

_MUSCLE_HEART = _group(
    "Muskel und Herz",
    {
        "ck": _p("CK", "U/L", 1, 50000, "kreatinkinase", "creatinkinase", "ck"),
        "ck_mb": _p("CK-MB", "U/L", 1, 2000, "ck-mb"),
        "troponin": _p(
            "Troponin",
            "ng/L",
            0,
            100000,
            "hs-troponin t",
            "hs-troponin i",
            "troponin t",
            "troponin i",
            "troponin",
        ),
        "nt_probnp": _p("NT-proBNP", "pg/mL", 5, 100000, "nt-probnp", "nt-pro-bnp", "nt-pro bnp"),
        "bnp": _p("BNP", "pg/mL", 1, 10000, "bnp"),
        "homocysteine": _p("Homocystein", "µmol/L", 1, 200, "homocystein", "homocysteine"),
    },
)

_LIPIDS = _group(
    "Fette",
    {
        "cholesterol_total": _p(
            "Cholesterin gesamt",
            "mg/dL",
            50,
            600,
            "cholesterin gesamt",
            "gesamtcholesterin",
            "gesamt-cholesterin",
            "cholesterin",
        ),
        "ldl": _p("LDL-Cholesterin", "mg/dL", 10, 500, "ldl-cholesterin", "ldl cholesterin", "ldl"),
        "hdl": _p("HDL-Cholesterin", "mg/dL", 5, 200, "hdl-cholesterin", "hdl cholesterin", "hdl"),
        "non_hdl": _p(
            "Non-HDL-Cholesterin", "mg/dL", 10, 600, "non-hdl-cholesterin", "non-hdl", "nicht-hdl"
        ),
        "vldl": _p("VLDL-Cholesterin", "mg/dL", 1, 300, "vldl-cholesterin", "vldl"),
        "triglycerides": _p("Triglyceride", "mg/dL", 10, 3000, "triglyceride", "triglyzeride"),
        "lipoprotein_a": _p(
            "Lipoprotein (a)", "mg/dL", 0.5, 500, "lipoprotein (a)", "lipoprotein a", "lp(a)"
        ),
        "apo_a1": _p(
            "Apolipoprotein A1",
            "mg/dL",
            20,
            300,
            "apolipoprotein a1",
            "apolipoprotein a-1",
            "apo a1",
        ),
        "apo_b": _p("Apolipoprotein B", "mg/dL", 10, 300, "apolipoprotein b", "apo b"),
    },
)

_SUGAR = _group(
    "Zucker",
    {
        "glucose": _p(
            "Glukose", "mg/dL", 20, 800, "glukose nüchtern", "glukose", "glucose", "blutzucker"
        ),
        "hba1c": _p(
            "HbA1c", "%", 3, 20, "hba1c", "hb a1c", "glykohämoglobin", "glykiertes hämoglobin"
        ),
        "hba1c_ifcc": _p("HbA1c (IFCC)", "mmol/mol", 10, 200, "hba1c", "hb a1c", "glykohämoglobin"),
        "insulin": _p("Insulin", "mIU/L", 0.5, 1000, "insulin"),
        "c_peptide": _p("C-Peptid", "ng/mL", 0.1, 30, "c-peptid", "c peptid"),
        "fructosamine": _p("Fructosamin", "µmol/L", 100, 800, "fructosamin"),
    },
)

_IRON = _group(
    "Eisenstoffwechsel",
    {
        "iron": _p("Eisen", "µg/dL", 5, 500, "eisen", "fe"),
        "ferritin": _p("Ferritin", "ng/mL", 1, 5000, "ferritin"),
        "transferrin_saturation": _p(
            "Transferrinsättigung", "%", 1, 100, "transferrinsättigung", "transferrin-sättigung"
        ),
        "transferrin": _p("Transferrin", "mg/dL", 50, 800, "transferrin"),
        "tibc": _p(
            "Eisenbindungskapazität",
            "µg/dL",
            100,
            800,
            "latente eisenbindungskapazität",
            "eisenbindungskapazität",
            "tibc",
        ),
        "soluble_transferrin_receptor": _p(
            "Löslicher Transferrinrezeptor",
            "mg/L",
            0.5,
            50,
            "löslicher transferrinrezeptor",
            "transferrinrezeptor",
            "stfr",
        ),
        "haptoglobin": _p("Haptoglobin", "mg/dL", 1, 600, "haptoglobin"),
    },
)

_THYROID = _group(
    "Schilddrüse",
    {
        "tsh": _p("TSH", "mIU/L", 0.001, 150, "tsh basal", "tsh"),
        "ft4": _p("fT4", "ng/dL", 0.1, 10, "freies thyroxin", "ft4", "f-t4"),
        "ft3": _p("fT3", "pg/mL", 0.5, 20, "freies trijodthyronin", "ft3", "f-t3"),
        "t4": _p("T4 gesamt", "µg/dL", 0.5, 30, "thyroxin gesamt", "thyroxin", "t4"),
        "t3": _p("T3 gesamt", "ng/dL", 10, 800, "trijodthyronin gesamt", "trijodthyronin", "t3"),
        "tpo_antibodies": _p(
            "TPO-Antikörper", "IU/mL", 0, 10000, "tpo-antikörper", "anti-tpo", "tpo-ak", "tpo"
        ),
        "tg_antibodies": _p(
            "Thyreoglobulin-Antikörper", "IU/mL", 0, 10000, "tg-antikörper", "anti-tg", "tg-ak"
        ),
        "trab": _p(
            "TSH-Rezeptor-Antikörper", "IU/L", 0, 500, "tsh-rezeptor-antikörper", "trak", "trab"
        ),
        "thyroglobulin": _p("Thyreoglobulin", "ng/mL", 0, 100000, "thyreoglobulin"),
        "calcitonin": _p("Calcitonin", "pg/mL", 0, 100000, "calcitonin"),
    },
)

_INFLAMMATION = _group(
    "Entzündung",
    {
        "crp": _p("CRP", "mg/L", 0.01, 500, "c-reaktives protein", "crp"),
        "hscrp": _p("hs-CRP", "mg/L", 0.01, 500, "hs-crp", "crp hochsensitiv", "crp (hs)"),
        "esr": _p(
            "Blutsenkung (BSG)",
            "mm/h",
            0,
            150,
            "blutkörperchensenkungsgeschwindigkeit",
            "blutsenkung",
            "senkungsgeschwindigkeit",
            "bsg",
        ),
        "procalcitonin": _p("Procalcitonin", "ng/mL", 0, 1000, "procalcitonin", "pct"),
        "il6": _p("Interleukin-6", "pg/mL", 0, 100000, "interleukin-6", "interleukin 6", "il-6"),
        "rheumatoid_factor": _p(
            "Rheumafaktor", "IU/mL", 0, 10000, "rheumafaktor", "rheumafaktoren", "rf"
        ),
        "igg": _p("Immunglobulin G", "g/L", 0.1, 60, "immunglobulin g", "igg"),
        "iga": _p("Immunglobulin A", "g/L", 0.01, 30, "immunglobulin a", "iga"),
        "igm": _p("Immunglobulin M", "g/L", 0.01, 30, "immunglobulin m", "igm"),
        "ige": _p("Immunglobulin E", "kU/L", 0, 100000, "gesamt-ige", "immunglobulin e", "ige"),
    },
)

_VITAMINS = _group(
    "Vitamine und Spurenelemente",
    {
        "vitamin_d": _p(
            "25-OH-Vitamin D",
            "ng/mL",
            1,
            200,
            "25-oh-vitamin d",
            "25-oh vitamin d",
            "25-hydroxy-vitamin d",
            "vitamin d",
        ),
        "vitamin_b12": _p("Vitamin B12", "pg/mL", 50, 3000, "vitamin b12", "cobalamin"),
        "holotranscobalamin": _p(
            "Holotranscobalamin", "pmol/L", 5, 500, "holotranscobalamin", "holo-tc", "aktives b12"
        ),
        "folate": _p("Folsäure", "ng/mL", 0.5, 100, "folsäure", "folat"),
        "vitamin_b6": _p("Vitamin B6", "µg/L", 1, 500, "vitamin b6", "pyridoxal-5-phosphat"),
        "vitamin_a": _p("Vitamin A", "mg/L", 0.05, 5, "vitamin a", "retinol"),
        "vitamin_e": _p("Vitamin E", "mg/L", 1, 100, "vitamin e", "alpha-tocopherol", "tocopherol"),
        "vitamin_c": _p("Vitamin C", "mg/dL", 0.05, 5, "vitamin c", "ascorbinsäure"),
        "zinc": _p("Zink", "µg/dL", 10, 400, "zink", "zn"),
        "copper": _p("Kupfer", "µg/dL", 10, 400, "kupfer", "cu"),
        "selenium": _p("Selen", "µg/L", 10, 400, "selen", "se"),
        "ceruloplasmin": _p("Coeruloplasmin", "mg/dL", 2, 100, "coeruloplasmin", "caeruloplasmin"),
    },
)

_COAGULATION = _group(
    "Gerinnung",
    {
        "quick": _p("Quick", "%", 5, 200, "thromboplastinzeit nach quick", "quick", "tpz"),
        "inr": _p("INR", "Ratio", 0.5, 15, "inr"),
        "ptt": _p("aPTT", "s", 10, 300, "partielle thromboplastinzeit", "aptt", "ptt"),
        "thrombin_time": _p("Thrombinzeit", "s", 5, 200, "thrombinzeit", "tz"),
        "fibrinogen": _p("Fibrinogen", "mg/dL", 50, 1500, "fibrinogen"),
        "d_dimer": _p("D-Dimere", "µg/L", 10, 100000, "d-dimere", "d-dimer"),
        "antithrombin": _p(
            "Antithrombin", "%", 5, 200, "antithrombin iii", "antithrombin", "at iii"
        ),
    },
)

_HORMONES = _group(
    "Hormone",
    {
        "testosterone": _p("Testosteron", "ng/mL", 0.01, 30, "testosteron gesamt", "testosteron"),
        "testosterone_free": _p(
            "Testosteron frei", "pg/mL", 0.1, 500, "freies testosteron", "testosteron frei"
        ),
        "shbg": _p("SHBG", "nmol/L", 1, 500, "shbg"),
        "estradiol": _p("Estradiol", "pg/mL", 1, 5000, "estradiol", "östradiol", "e2"),
        "progesterone": _p("Progesteron", "ng/mL", 0.05, 200, "progesteron"),
        "lh": _p("LH", "U/L", 0.1, 500, "luteinisierendes hormon", "lh"),
        "fsh": _p("FSH", "U/L", 0.1, 500, "follikelstimulierendes hormon", "fsh"),
        "prolactin": _p("Prolaktin", "ng/mL", 0.5, 1000, "prolaktin", "prolactin"),
        "cortisol": _p("Cortisol", "µg/dL", 0.5, 100, "cortisol"),
        "dhea_s": _p("DHEA-S", "µg/dL", 5, 1000, "dhea-sulfat", "dhea-s", "dheas"),
        "igf1": _p("IGF-1", "ng/mL", 10, 1000, "igf-1", "igf1", "somatomedin c"),
        "pth": _p("Parathormon", "pg/mL", 1, 3000, "parathormon", "pth", "intaktes pth"),
        "acth": _p("ACTH", "pg/mL", 1, 2000, "acth"),
        "psa": _p("PSA", "ng/mL", 0, 1000, "prostataspezifisches antigen", "psa gesamt", "psa"),
    },
)

_URINE = _group(
    "Urin",
    {
        "urine_creatinine": _p(
            "Kreatinin im Urin",
            "mg/dL",
            1,
            600,
            "kreatinin im urin",
            "kreatinin (urin)",
            "kreatinin urin",
        ),
        "urine_albumin": _p(
            "Albumin im Urin", "mg/L", 0, 10000, "albumin im urin", "albumin (urin)", "mikroalbumin"
        ),
        "urine_acr": _p(
            "Albumin/Kreatinin-Quotient",
            "mg/g",
            0,
            50000,
            "albumin/kreatinin-quotient",
            "albumin-kreatinin-quotient",
            "albumin/kreatinin-ratio",
            "acr",
        ),
        "urine_protein": _p(
            "Eiweiß im Urin",
            "mg/L",
            0,
            50000,
            "eiweiß im urin",
            "protein im urin",
            "protein (urin)",
        ),
        "urine_sodium": _p(
            "Natrium im Urin", "mmol/L", 1, 500, "natrium im urin", "natrium (urin)"
        ),
        "urine_potassium": _p(
            "Kalium im Urin", "mmol/L", 1, 500, "kalium im urin", "kalium (urin)"
        ),
        "urine_uric_acid": _p(
            "Harnsäure im Urin", "mg/dL", 1, 200, "harnsäure im urin", "harnsäure (urin)"
        ),
    },
)

_MARKERS = _group(
    "Tumormarker und weitere",
    {
        "cea": _p("CEA", "ng/mL", 0, 10000, "carcinoembryonales antigen", "cea"),
        "afp": _p("AFP", "ng/mL", 0, 100000, "alpha-1-fetoprotein", "alpha-fetoprotein", "afp"),
        "ca19_9": _p("CA 19-9", "U/mL", 0, 100000, "ca 19-9", "ca19-9"),
        "ca125": _p("CA 125", "U/mL", 0, 100000, "ca 125", "ca125"),
        "beta_hcg": _p("beta-HCG", "mIU/mL", 0, 1000000, "beta-hcg", "ß-hcg", "hcg"),
        "creatinine_clearance": _p(
            "Kreatinin-Clearance", "mL/min", 1, 300, "kreatinin-clearance", "creatinin-clearance"
        ),
        "ldl_hdl_ratio": _p("LDL/HDL-Quotient", "Ratio", 0.1, 20, "ldl/hdl-quotient", "ldl/hdl"),
        "cholesterol_hdl_ratio": _p(
            "Cholesterin/HDL-Quotient", "Ratio", 0.5, 30, "cholesterin/hdl-quotient", "chol/hdl"
        ),
    },
)

PARAMETERS: dict[str, Parameter] = {
    **_BLOOD_COUNT,
    **_DIFFERENTIAL,
    **_ELECTROLYTES,
    **_KIDNEY,
    **_LIVER,
    **_MUSCLE_HEART,
    **_LIPIDS,
    **_SUGAR,
    **_IRON,
    **_THYROID,
    **_INFLAMMATION,
    **_VITAMINS,
    **_COAGULATION,
    **_HORMONES,
    **_URINE,
    **_MARKERS,
}

# Parameters of the user (own name and unit) get this key prefix, see ``custom_key``.
CUSTOM_PREFIX = "custom_"
