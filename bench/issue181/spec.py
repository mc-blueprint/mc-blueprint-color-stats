"""Issue #181 事前固定評価計画（v1.2）の固定定数・構成定義。"""

from colorstats.analyze import region_policy

PLAN_VERSION = "issue181-eval-plan-v1"
SAMPLE_SEED = 20261216
UI_ORDER_SEED = "issue181-ui-order-20261216"
POINT_SEED = "issue181-points-v1-20261216"
BOOT_SEED = 20261216
BOOT_ITERATIONS = 10_000

SAMPLES_PER_STRATUM = 8
MIN_POOL_PER_STRATUM = 12
POINTS_PER_IMAGE = 25
GRID_SIZE = 5
TOTAL_IMAGES = 48
TOTAL_POINTS = TOTAL_IMAGES * POINTS_PER_IMAGE

STRATA_PRIORITY = (
    "rock_scree_talus",
    "tree_rock_boundary",
    "rock_face_cliff",
    "wooded_mountain_no_rock",
    "standalone_trees",
    "non_tree_non_rock_negative",
)
STRATA_SORTED = tuple(sorted(STRATA_PRIORITY))
ROCK_NEGATIVE_STRATA = ("wooded_mountain_no_rock", "non_tree_non_rock_negative")

STRATA_QUERIES = {
    "rock_scree_talus": ("scree talus slope mountain", "boulder scree landscape"),
    "tree_rock_boundary": ("trees rocky cliff landscape", "pine trees rock outcrop cliff"),
    "rock_face_cliff": ("granite rock cliff face", "limestone cliff rock wall"),
    "wooded_mountain_no_rock": ("forested mountain hills green", "wooded hills forest slope"),
    "standalone_trees": ("lone tree meadow landscape", "single oak tree field"),
    "non_tree_non_rock_negative": ("sand dunes desert erg", "grassland steppe prairie plain"),
}

COMMON_EXCLUDE_WORDS = (
    "map", "maps", "diagram", "illustration", "drawing", "painting",
    "coat of arms", "herbarium", "microscope", "statue", "sculpture", "indoor", "museum",
)

STRATUM_EXCLUDE_WORDS = {
    "rock_scree_talus": COMMON_EXCLUDE_WORDS,
    "tree_rock_boundary": COMMON_EXCLUDE_WORDS,
    "rock_face_cliff": (*COMMON_EXCLUDE_WORDS, "forest", "forests", "woodland", "trees"),
    "wooded_mountain_no_rock": (
        *COMMON_EXCLUDE_WORDS, "cliff", "cliffs", "crag", "outcrop", "rock face",
        "canyon", "gorge", "quarry", "scree", "talus", "glacier", "snow",
    ),
    "standalone_trees": (
        *COMMON_EXCLUDE_WORDS, "cliff", "cliffs", "mountain", "mountains",
        "rock", "rocks", "boulder", "snow",
    ),
    "non_tree_non_rock_negative": (
        *COMMON_EXCLUDE_WORDS, "tree", "trees", "forest", "forests", "woodland",
        "pine", "oak", "palm", "bush", "shrub", "rock", "rocks", "rocky",
        "cliff", "cliffs", "boulder", "boulders", "crag", "scree", "talus",
        "mountain", "mountains",
    ),
}

POINT_LABELS = (
    "tree",
    "rock_face",
    "rock_scree",
    "other_ground",
    "sky",
    "artificial_or_person",
    "ambiguous",
)

POINT_LABEL_RUBRIC = {
    "tree": (
        "立木（幹・樹冠）", "1",
        "主幹または明確な樹高を持つ立木の葉・枝・樹冠・幹（遠景森林斜面の高木樹冠を含む）",
    ),
    "rock_face": (
        "露出岩盤・崖面", "2",
        "連続した固着岩肌・岩壁・崖・露頭（草木に覆われていない岩盤の表面）",
    ),
    "rock_scree": (
        "崩石・ガレ場・転石", "3",
        "砕けた岩屑の堆積・ガレ場・ザレ場・河原の転石や遊離岩塊群",
    ),
    "other_ground": (
        "その他自然地表・低草・灌木", "4",
        "草地・低草花・シダ・苔・低い灌木/低木/薮・土・砂・雪氷・水面・未舗装道",
    ),
    "sky": ("空・雲", "5", "空・雲・濃霧で背景地形が見えない点"),
    "artificial_or_person": (
        "人工物・建物・人物・動物", "6",
        "建物・壁・屋根・柵・舗装道路・標識・車両・人物・動物",
    ),
    "ambiguous": (
        "判別不能・境界線上", "0",
        "境界1〜2px上、樹冠の微細な隙間、高木か低灌木か判別不能、逆光黒潰れ・霧等",
    ),
}

BASE_PROMPTS_20 = {
    "column": "column",
    "door": "door",
    "fence": "fence",
    "gable_wall": "gable wall",
    "ground_grass": "grass",
    "ground_soil": "soil",
    "path": "paved path",
    "path_natural": "dirt path",
    "railing": "railing",
    "rock_face": "rock cliff",
    "rock_scree": "loose rocks",
    "sand": "sand",
    "stairs_entry": "entrance stairs",
    "tree_trunk": "tree trunk",
    "vegetation_tree_canopy": "tree canopy",
    "wall_main": "building wall",
    "wall_secondary": "secondary building wall",
    "water": "water",
    "window_frame": "window frame",
    "window_glass": "window glass",
}

_C1_OVERRIDE = {
    "vegetation_tree_canopy": "trees and forest foliage",
    "tree_trunk": "tree trunk and branches",
    "rock_face": "bare rock cliff face",
    "rock_scree": "scree gravel and loose boulders",
}

_C2_OVERRIDE = {
    "vegetation_tree_canopy": "standing trees",
    "tree_trunk": "wooden tree trunk",
    "rock_face": "exposed bedrock wall",
    "rock_scree": "talus rock debris",
}

CANDIDATE_CONFIGS = {
    "C0": {
        "dino_repo": "IDEA-Research/grounding-dino-tiny",
        "dino_revision": "a2bb814dd30d776dcf7e30523b00659f4f141c71",
        "sam2_repo": "facebook/sam2.1-hiera-tiny",
        "sam2_revision": "de431c4043854a71d8101e17995dfe596bf101a5",
        "model_subdirs": {"dino": "dino", "sam2": "sam2", "oneformer": "oneformer"},
        "prompts": dict(BASE_PROMPTS_20),
    },
    "C1": {
        "dino_repo": "IDEA-Research/grounding-dino-tiny",
        "dino_revision": "a2bb814dd30d776dcf7e30523b00659f4f141c71",
        "sam2_repo": "facebook/sam2.1-hiera-tiny",
        "sam2_revision": "de431c4043854a71d8101e17995dfe596bf101a5",
        "model_subdirs": {"dino": "dino", "sam2": "sam2", "oneformer": "oneformer"},
        "prompts": {**BASE_PROMPTS_20, **_C1_OVERRIDE},
    },
    "C2": {
        "dino_repo": "IDEA-Research/grounding-dino-tiny",
        "dino_revision": "a2bb814dd30d776dcf7e30523b00659f4f141c71",
        "sam2_repo": "facebook/sam2.1-hiera-tiny",
        "sam2_revision": "de431c4043854a71d8101e17995dfe596bf101a5",
        "model_subdirs": {"dino": "dino", "sam2": "sam2", "oneformer": "oneformer"},
        "prompts": {**BASE_PROMPTS_20, **_C2_OVERRIDE},
    },
    "C3": {
        "dino_repo": "IDEA-Research/grounding-dino-base",
        "dino_revision": "12bdfa3120f3e7ec7b434d90674b3396eccf88eb",
        "sam2_repo": "facebook/sam2.1-hiera-base-plus",
        "sam2_revision": "b7320756a13354e7530a63935656d35b2f91a290",
        "model_subdirs": {
            "dino": "dino-base",
            "sam2": "sam2-base-plus",
            "oneformer": "oneformer",
        },
        "prompts": {**BASE_PROMPTS_20, **_C1_OVERRIDE},
    },
}

CANDIDATE_ORDER = ("C0", "C1", "C2", "C3")

POLICY_CONFIGS = {
    "P0": (region_policy.GROUND_V3_METHOD, region_policy.GROUND_V3_VERSION),
    "P_tree": (region_policy.V4_TREE_METHOD, region_policy.V4_TREE_VERSION),
    "P_rock_face": (region_policy.V4_ROCK_FACE_METHOD, region_policy.V4_ROCK_FACE_VERSION),
    "P_rock_both": (region_policy.V4_ROCK_BOTH_METHOD, region_policy.V4_ROCK_BOTH_VERSION),
    "P_full_face": (region_policy.V4_FULL_FACE_METHOD, region_policy.V4_FULL_FACE_VERSION),
    "P_full_both": (region_policy.V4_FULL_BOTH_METHOD, region_policy.V4_FULL_BOTH_VERSION),
}

POLICY_ORDER = ("P0", "P_tree", "P_rock_face", "P_rock_both", "P_full_face", "P_full_both")

EXIST_ROLES = ("tree", "ground_grass", "sand", "path_natural", "water", "wall")
EMPTY_V3_ROLES = ("rock_face", "rock_scree", "ground_soil", "snow_ice")
EVAL_ROLES = (*EXIST_ROLES, *EMPTY_V3_ROLES)

DISABLED_ROLES_BY_POLICY = {
    "P0": ("ground_soil", "snow_ice", "rock_face", "rock_scree"),
    "P_tree": ("ground_soil", "snow_ice", "rock_face", "rock_scree"),
    "P_rock_face": ("ground_soil", "snow_ice", "rock_scree"),
    "P_rock_both": ("ground_soil", "snow_ice"),
    "P_full_face": ("ground_soil", "snow_ice", "rock_scree"),
    "P_full_both": ("ground_soil", "snow_ice"),
}

CONFIG_ROLES = (
    "baseline_v3",
    "selected_v4",
    "fallback_full_face_v4",
    "fallback_tree_v4",
    "fallback_rock_both_v4",
    "fallback_rock_face_v4",
    "fallback_p0_tree_v4",
)
