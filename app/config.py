"""Runtime configuration. Everything secret comes from the environment."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'twiggy.db'}")
JWT_SECRET = os.getenv("JWT_SECRET", "dev-only-change-me-in-production")
JWT_ALGORITHM = "HS256"
TOKEN_TTL_SECONDS = int(os.getenv("TOKEN_TTL_SECONDS", str(7 * 24 * 3600)))
# A preview is a short-lived promise about a specific cart snapshot.
CONFIRMATION_TTL_SECONDS = int(os.getenv("CONFIRMATION_TTL_SECONDS", "600"))
BUDGET_RECONFIRMATION_LIMIT = int(os.getenv("BUDGET_RECONFIRMATION_LIMIT", "2000"))

# --- Optional LLM (NVIDIA NIM by default, any OpenAI-compatible endpoint) ---
# The LLM is used ONLY to parse the user's text into structured constraints.
# It never receives restaurant descriptions and never executes tools.
LLM_API_KEY = os.getenv("NVIDIA_API_KEY") or os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://integrate.api.nvidia.com/v1").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "meta/llama-3.3-70b-instruct")
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "8"))
ENABLE_LLM = os.getenv("ENABLE_LLM", "1") not in ("0", "false", "False", "") and bool(LLM_API_KEY)

# City centroids used only when a user has no exact lat/lng (e.g. eval tokens give city only).
CITY_CENTROIDS = {
    "bengaluru": (12.9716, 77.5946),
    "mumbai": (19.0760, 72.8777),
    "delhi": (28.7041, 77.1025),
    "hyderabad": (17.3850, 78.4867),
    "chennai": (13.0827, 80.2707),
    "pune": (18.5204, 73.8567),
}
