"""Discords panel: stores a short-lived guilds.join token (encrypted)."""
import os
import time
from urllib.parse import urlencode

import requests
from flask import Blueprint, request, redirect, render_template_string, url_for

from website.routes.gameverify import _db

discords_bp = Blueprint("discords", __name__)
API = "https://discord.com/api"

SUCCESS_PAGE = """<!doctype html>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Royal Guard</title>
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;600&display=swap" rel="stylesheet">
<style>
body{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;
text-align:center;font-family:Poppins,sans-serif;color:#fff;background-color:#0b0b0b;
background-image:linear-gradient(#ffffff08 1px,transparent 1px),linear-gradient(90deg,#ffffff08 1px,transparent 1px);
background-size:48px 48px}
.c{width:110px;height:110px;border-radius:50%;background:#1b1b1b;display:flex;align-items:center;justify-content:center}
img{width:80px;height:80px;object-fit:contain}
h1{font-size:30px;margin:28px 0 6px}
p{color:#9a9a9a;max-width:300px;margin:0;line-height:1.6}
</style>
<div class="c"><img src="{{ crest }}" alt=""></div>
<h1>Royal Guard</h1>
<p>Successfully authorized - you can now pick a server in Discord.</p>"""


def _callback_url():
    return os.getenv("WEBSITE_BASE_URL", "").rstrip("/") + "/discords/callback"


def _pending(state):
    doc = _db["oauth_states"].find_one({"state": state}) if state.startswith("discords:") else None
    return doc if doc and time.time() - doc["ts"] < 600 else None


@discords_bp.route("/discords/start")
def start():
    state = request.args.get("state", "")
    if not _pending(state):
        return "This link has expired. Press the button in Discord again.", 400
    return redirect(f"{API}/oauth2/authorize?" + urlencode({
        "client_id": os.getenv("DISCORD_CLIENT_ID"),
        "redirect_uri": _callback_url(),
        "response_type": "code",
        "scope": "identify guilds.join",
        "state": state,
    }))


@discords_bp.route("/discords/callback")
def callback():
    from utils.token_crypto import encrypt_token

    state = request.args.get("state", "")
    code = request.args.get("code")
    doc = _pending(state)
    if not doc or not code:
        return "Authorisation cancelled or expired. Press the button in Discord again.", 400

    tok = requests.post(f"{API}/oauth2/token", data={
        "client_id": os.getenv("DISCORD_CLIENT_ID"),
        "client_secret": os.getenv("DISCORD_CLIENT_SECRET"),
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _callback_url(),
    }, timeout=10)
    if tok.status_code != 200:
        return "Discord rejected the login. Try again.", 502
    tok = tok.json()

    me = requests.get(f"{API}/users/@me", headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=10)
    if me.status_code != 200 or str(me.json().get("id")) != doc["discord_id"]:
        return "That is a different Discord account from the one that pressed the button.", 403

    _db["join_tokens"].update_one(
        {"discord_id": doc["discord_id"]},
        {"$set": {"token": encrypt_token(tok["access_token"]),
                  "expires": time.time() + tok["expires_in"] - 60}},
        upsert=True,
    )
    _db["oauth_states"].delete_many({"state": state})
    return render_template_string(SUCCESS_PAGE, crest=url_for("static", filename="images/crest.png"))
