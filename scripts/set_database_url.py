"""Set DATABASE_URL in .env. It only asks for your database password (typed hidden, never printed).

    .venv/bin/python scripts/set_database_url.py

The project is read from SUPABASE_URL in .env. The script finds the right Supabase connection pooler
(Transaction mode, port 6543, which works from Vercel) by trying it with your password, then saves the
connection string with the password safely encoded. Nothing is changed unless the connection works.

Options: --region eu-west-1 (your project's region; default eu-west-1).
"""
import getpass
import re
import sys
from pathlib import Path
from urllib.parse import quote

ENV = Path(__file__).resolve().parent.parent / ".env"


def env_value(name: str) -> str:
    if not ENV.exists():
        return ""
    for line in ENV.read_text().splitlines():
        m = re.match(rf"^\s*{name}\s*=\s*(.*)$", line)
        if m:
            return m.group(1).strip().strip("\"'")
    return ""


def save(url: str):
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


def main():
    region = sys.argv[sys.argv.index("--region") + 1] if "--region" in sys.argv else "eu-west-1"
    m = re.match(r"^https://([a-z0-9]{20})\.supabase\.co/?$", env_value("SUPABASE_URL"))
    if not m:
        sys.exit("SUPABASE_URL in .env must be your project URL, e.g. https://abcd...xyz.supabase.co")
    ref = m.group(1)
    print(f"Supabase project: {ref} (region {region})")

    password = getpass.getpass("Database password (you won't see it as you type, press Enter when done): ")
    if not password:
        sys.exit("No password entered. Nothing was changed.")
    if password.startswith(("postgres://", "postgresql://")):
        sys.exit("That's a connection string, not the password. Run the script again and type only the password.")

    import psycopg
    encoded = quote(password, safe="")
    wrong_password = False
    for host in (f"aws-0-{region}.pooler.supabase.com", f"aws-1-{region}.pooler.supabase.com"):
        url = f"postgresql://postgres.{ref}:{encoded}@{host}:6543/postgres"
        print(f"Trying {host} ...")
        try:
            with psycopg.connect(url, prepare_threshold=None, connect_timeout=15) as c:
                c.execute("select 1")
        except Exception as e:  # the error text is never printed: it can contain the password
            text = str(e).lower()
            if "password authentication failed" in text:
                wrong_password = True
                break
            continue  # "tenant or user not found": the project lives on the other pooler
        save(url)
        print("Connected. DATABASE_URL saved to .env.")
        print("Put the same DATABASE_URL in Vercel > Settings > Environment Variables.")
        return
    if wrong_password:
        sys.exit("Wrong password. Reset it in Supabase > Project Settings > Database > Reset database password, "
                 "then run this again. Nothing was changed.")
    sys.exit("Could not reach your project through the pooler. If your project isn't in eu-west-1, run again with "
             "--region <your-region> (see Supabase > Project Settings > General). Nothing was changed.")


if __name__ == "__main__":
    main()
