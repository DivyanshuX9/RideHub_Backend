import os
import httpx
from dotenv import load_dotenv

load_dotenv()

SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")        # e.g. https://lribqnevblshnblqkegi.supabase.co
SUPABASE_KEY = (os.getenv("SUPABASE_SERVICE_KEY") or "").strip() # service_role key


def supabase_headers():
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def rest(path: str) -> str:
    return f"{SUPABASE_URL}/rest/v1/{path}"
