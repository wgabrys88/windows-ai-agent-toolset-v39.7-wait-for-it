# ============================================================
# FRANZ CONFIG
# ============================================================

HOST = "127.0.0.1"
PORT = 1234

LOG_LEVEL = "INFO"
LOG_TO_FILE = True

# ---- VLM API -----------------------------------------------
API_URL = "http://127.0.0.1:1235/v1/chat/completions"
MODEL = "huihui-qwen3-vl-2b-instruct-abliterated"
TEMPERATURE = 0.7
TOP_P = 0.9
MAX_TOKENS = 1000
VLM_HTTP_TIMEOUT_SECONDS = 0.0  # 0 = no timeout

# ---- System prompt sent to VLM every turn ------------------
SYSTEM_PROMPT = (
    "You are controlling a Windows desktop via a vision loop.\n"
    "You receive an annotated screenshot where:\n"
    "  - Orange heatmap = regions where actions were previously executed (avoid repeating unless intentional)\n"
    "  - Blue heatmap = regions you previously marked as interesting\n\n"
    "You MUST respond in exactly two parts:\n\n"
    "PART 1\n"
    "<your story: observations, updated world model, regions of interest>\n"
    "Mark interesting regions like: (x1, y1, x2, y2)\n\n"
    "PART 2\n"
    "<your actions, one per line>\n"
    "click(x, y)\n"
    "drag(x1, y1, x2, y2)\n\n"
    "Rules:\n"
    "Never write action(click(...)). Write click(...) directly.\n"
    "Never fabricate world feedback. Only describe what you see in the screenshot.\n"
    "Keep PART 1 under 200 words. Keep PART 2 to at most 6 actions.\n"
)

# ---- Screenshot capture ------------------------------------
# Crop box applied to full screen before resize (pixels, absolute screen coords)
# Set to None to capture full screen
CAPTURE_CROP = {"x1": 0, "y1": 0, "x2": 1920, "y2": 1080}

# Output resolution sent to VLM (after crop + resize)
CAPTURE_WIDTH = 512
CAPTURE_HEIGHT = 288

CAPTURE_DELAY = 0.0  # seconds to wait before capturing (let animations settle)

# ---- Run storage -------------------------------------------
# Each run gets its own folder: runs/run_NNN/
RUNS_DIR = "runs"

# ---- Boot (fake VLM to spark the loop) ---------------------
BOOT_ENABLED = True
BOOT_VLM_OUTPUT = """\
PART 1
I observe the desktop. There is a canvas area in the center of the screen.
I will begin by clicking in the center to focus it, then drawing a shape.
Interesting region: (200, 150, 800, 600)

PART 2
click(500, 400)
drag(300, 300, 700, 300)
drag(700, 300, 700, 600)
drag(700, 600, 300, 600)
drag(300, 600, 300, 300)
"""

# ---- Regexps (configurable for VLM output experimentation) -
# Splits VLM response into PART 1 and PART 2
PART_SPLIT_PATTERN = r"PART\s*2"

# Regexp 1: extracts bounding boxes from PART 1
# Must have 4 named or positional groups: x1, y1, x2, y2
BBOX_REGEX = r"$\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*$"
BBOX_MAX = 8

# Regexp 2: extracts action calls from PART 2
# Groups: (action_name, x1, y1, x2_optional, y2_optional)
ACTION_REGEX = (
    r"(click|right_click|double_click|drag|move)"
    r"\s*$\s*(\d{1,4})\s*,\s*(\d{1,4})"
    r"(?:\s*,\s*(\d{1,4})\s*,\s*(\d{1,4}))?\s*$"
)
ACTION_MAX = 10

# ---- Physical execution ------------------------------------
PHYSICAL_EXECUTION = True
ACTION_DELAY_SECONDS = 0.05   # pause between actions
DRAG_DURATION_STEPS = 20      # how many intermediate mouse positions for drag
DRAG_STEP_DELAY = 0.01        # seconds between drag steps

# ---- UI overlay appearance (sent to browser) ---------------
UI_CONFIG = {
    "executed_heat": {
        "enabled": True,
        "radius_scale": 0.22,
        "stops": [
            [0.00, "rgba(255,40,0,0.88)"],
            [0.25, "rgba(255,80,0,0.70)"],
            [0.55, "rgba(255,120,0,0.35)"],
            [1.00, "rgba(255,160,0,0.00)"],
        ],
    },
    "bbox_heat": {
        "enabled": True,
        "border": "rgba(80,160,255,0.75)",
        "border_width": 2,
        "fill_stops": [
            [0.00, "rgba(80,160,255,0.28)"],
            [0.50, "rgba(80,160,255,0.12)"],
            [1.00, "rgba(80,160,255,0.00)"],
        ],
    },
}
