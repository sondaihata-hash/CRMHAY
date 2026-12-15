import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
os.chdir(BASE_DIR)
os.environ["CRM_ENABLE_LOCAL_FACEBOOK_SCHEDULER"] = "1"
# The Windows watchdog starts Ollama before this process. Keep AI extraction
# local by default; explicit environment settings still take precedence.
os.environ.setdefault("CRM_LOCAL_AI_URL", "http://127.0.0.1:11434/api/generate")
os.environ.setdefault("CRM_LOCAL_AI_MODEL", "qwen2.5:3b")
sys.path.insert(0, str(BASE_DIR))

from waitress import serve

from app import app

serve(app, host="127.0.0.1", port=5000, threads=8)
