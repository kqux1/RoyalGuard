"""Discords panel: stores a short-lived guilds.join token (encrypted)."""
import os
import secrets
import time
from urllib.parse import urlencode

import requests
from flask import Blueprint, request, redirect

from website.routes.gameverify import _db

discords_bp = Blueprint("discords", __name__)
API = "https://discord.com/api"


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
    return "<h2>Successfully authorised. Go back to Discord and pick a server.</h2>"
