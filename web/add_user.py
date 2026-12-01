"""Create (or update) a Paperlift account from the command line.

    python add_user.py <role> <email> <password> [--plan PLAN]

    role      admin | user
    password  the password, or "-" to type it without echo (keeps it out of shell history)
    --plan    free | essentiel | pro | entreprise | onprem (default: DEFAULT_PLAN from .env)

If the e-mail already has an account, its role and password are updated (and its plan, when --plan
is given): handy to reset a forgotten admin password. Uses the same database as the web app
(WEB_DATABASE_URL, else SQLite in WEB_DATA_DIR).

Docker:  docker compose exec web python add_user.py admin admin@exemple.ma -
"""
import argparse
import getpass
import sys

from webapp import config, db, plans
from webapp.main import EMAIL_RE


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Create or update a Paperlift account.")
    ap.add_argument("role", choices=["admin", "user"])
    ap.add_argument("email")
    ap.add_argument("password", help='password, or "-" to type it')
    ap.add_argument("--plan", choices=sorted(plans.PLANS), default=None)
    args = ap.parse_args(argv)

    email = args.email.strip().lower()
    if not EMAIL_RE.match(email):
        print(f"Adresse e-mail invalide : {email}", file=sys.stderr)
        return 2
    password = getpass.getpass("Mot de passe : ") if args.password == "-" else args.password
    if len(password) < 8:
        print("Le mot de passe doit contenir au moins 8 caractères.", file=sys.stderr)
        return 2

    db.init()
    is_admin = args.role == "admin"
    existing = db.get_user_by_email(email)
    if existing:
        fields = {"is_admin": is_admin}
        if args.plan:
            fields["plan"] = args.plan
        db.update_user(existing["id"], **fields)
        with db.conn() as c:
            c.execute("UPDATE accounts_users SET password_hash=? WHERE id=?", (db.hash_password(password), existing["id"]))
            c.execute("DELETE FROM accounts_sessions WHERE user_id=?", (existing["id"],))  # log out old sessions
        user = db.get_user(existing["id"])
        action = "mis à jour"
    else:
        user = db.create_user(email, password, plan=args.plan or config.DEFAULT_PLAN, is_admin=is_admin)
        action = "créé"
    print(f"Compte {action} : #{user['id']} {user['email']} · {'admin' if user['is_admin'] else 'utilisateur'} "
          f"· formule {plans.get(user['plan'])['label']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
