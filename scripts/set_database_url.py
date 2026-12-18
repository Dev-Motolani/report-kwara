"""Set DATABASE_URL in .env from Supabase's Transaction pooler string, with the password safely URL-encoded.

Run it yourself in a terminal (the password is typed hidden and never printed):

    .venv/bin/python scripts/set_database_url.py

1. In Supabase, click Connect, choose "Transaction pooler", and copy the string as shown
   (it contains [YOUR-PASSWORD]).
2. Paste it when asked, then type your database password.
"""
import getpass
import re
import sys
from pathlib import Path
from urllib.parse import quote

ENV = Path(__file__).resolve().parent.parent / ".env"


def main():
    template = input("Paste the Transaction pooler string (with [YOUR-PASSWORD] in it):\n> ").strip().strip("\"'")
    if "[YOUR-PASSWORD]" not in template:
        sys.exit("That string has no [YOUR-PASSWORD] placeholder. Copy it again from Supabase > Connect > Transaction pooler.")
    if "pooler.supabase.com" not in template or ":6543/" not in template:
        sys.exit("That isn't the Transaction pooler string (host ...pooler.supabase.com, port 6543). "
                 "The direct db.<ref>.supabase.co host is IPv6-only and won't work from Vercel.")
    password = getpass.getpass("Database password (hidden): ")
    if not password:
        sys.exit("No password entered.")
    url = template.replace("[YOUR-PASSWORD]", quote(password, safe=""))

    print("Testing the connection...")
    try:
        import psycopg
        with psycopg.connect(url, prepare_threshold=None, connect_timeout=15) as c:
            c.execute("select 1")
    except Exception as e:  # don't echo the message: it can contain the host or password
        sys.exit(f"Connection failed ({type(e).__name__}). Check the password, or reset it in "
                 "Supabase > Project Settings > Database. .env was not changed.")

    lines = ENV.read_text().splitlines() if ENV.exists() else []
    out, done = [], False
    for line in lines:
        if re.match(r"^\s*DATABASE_URL\s*=", line):
            out.append(f"DATABASE_URL={url}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"DATABASE_URL={url}")
    ENV.write_text("\n".join(out) + "\n")
    print("Connected. DATABASE_URL saved to .env. Use the same value in Vercel's environment variables.")


if __name__ == "__main__":
    main()
