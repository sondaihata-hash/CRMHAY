import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
os.chdir(BASE_DIR)
os.environ["CRM_ENABLE_LOCAL_FACEBOOK_SCHEDULER"] = "1"
os.environ["CRM_ENABLE_MARKETING_DAILY_SCHEDULER"] = "1"
os.environ["FACEBOOK_FETCH_PROFILE"] = "true"
sys.path.insert(0, str(BASE_DIR))

from waitress import serve

from app import app

serve(app, host="127.0.0.1", port=5000, threads=8)
