"""
Run this script to export all user emails from the database to data/emails.txt
Usage: python export_emails.py
"""
import os, sys
sys.path.insert(0, os.path.dirname(__file__))
import app as application

with application.app.app_context():
    users = application.User.query.order_by(application.User.id).all()
    path = os.path.join(os.path.dirname(__file__), "data", "emails.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    emails = [u.email.strip().lower() for u in users if u.email and u.email.strip()]
    with open(path, "w") as f:
        for e in emails:
            f.write(e + "\n")
    print(f"Exported {len(emails)} emails to {path}")
    for e in emails:
        print(" ", e)
