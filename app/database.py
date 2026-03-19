import os
import socket
import psycopg2
from urllib.parse import urlparse, unquote
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")


def get_connection():
    parsed = urlparse(DATABASE_URL)
    host = parsed.hostname

    # Resolve to IPv4 to avoid Render → Supabase IPv6 issue
    try:
        infos = socket.getaddrinfo(host, parsed.port, socket.AF_INET, socket.SOCK_STREAM)
        host = infos[0][4][0]
    except Exception:
        pass  # fall back to hostname

    return psycopg2.connect(
        host=host,
        port=parsed.port or 5432,
        dbname=parsed.path.lstrip("/"),
        user=unquote(parsed.username),
        password=unquote(parsed.password),
        sslmode="require",
        connect_timeout=10,
    )
