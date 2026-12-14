# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp==1.30.0"]
# ///
"""Local DeRAS MCP bridge. The server can propose writes, never approve them."""

import argparse
import contextlib
import getpass
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from typing import Literal
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

PORTAL = "https://deras.robocoin.io"
HOME = Path(os.getenv("ROC_SDK_HOME", Path.home() / ".roc-robot-sdk")).resolve()
CORE = Path(__file__).resolve().with_name("roc-robot-tpm-sdk.sh")
Category = Literal["WHEELED", "CLEANING", "DRONE", "SHUTTLE", "INSPECTION", "GO2"]
Action = Literal["STAND_UP", "STOP"]
mcp = FastMCP("RoboCoin DeRAS")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
DRAFT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


class Refused(Exception):
    """Operator-safe errors only. Never return HTTP bodies, credentials or device logs."""


def core(*args, secret=None, expected_id=None):
    env = {**os.environ, "ROC_SDK_HOME": str(HOME)}
    if expected_id:
        env["ROC_EXPECTED_ROBOT_ID"] = str(expected_id)
    result = subprocess.run(
        ["bash", str(CORE), *args], input=secret or "", capture_output=True,
        text=True, timeout=90, env=env,
    )
    if result.returncode:
        raise Refused("SDK operation did not complete. Check the controller locally.")
    return result.stdout


def local_id():
    path = HOME / "robot-id"
    raw = path.read_text().strip() if path.is_file() else ""
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,17}", raw) else None


@mcp.tool(annotations=READ)
def deras_account() -> dict:
    """Guide a human to register or sign in. Never ask for credentials in chat."""
    return {
        "portal": PORTAL + "/#/login?mode=register&redirect=user",
        "robotCenter": PORTAL + "/#/user",
        "next": "Select Register, verify your account and sign in personally. "
                "Keep passwords, codes, access tokens and binding tokens out of chat.",
    }


@mcp.tool(annotations=READ)
def sdk_status() -> dict:
    """Read local SDK diagnostics. A recent signed heartbeat is not proof of work."""
    try:
        status = json.loads(core("doctor", "--json"))
        return {k: status[k] for k in ("sdkVersion", "binding", "heartbeat")}
    except (OSError, ValueError, KeyError, Refused, subprocess.SubprocessError):
        return {"binding": "unknown", "heartbeat": "unknown"}


@contextlib.contextmanager
def store():
    path = HOME / "mcp"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise Refused("Use a private, operator-owned MCP state directory.")
    with contextlib.closing(sqlite3.connect(path / "requests.db", timeout=3)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, kind TEXT, payload TEXT, created INTEGER,
                expires INTEGER, status TEXT, result TEXT)""")
            now = int(time.time())
            db.execute("DELETE FROM requests WHERE created < ?", (now - 86400,))
            db.execute("UPDATE requests SET status='expired' WHERE status='pending' "
                       "AND (expires <= ? OR created > ?)", (now, now))
            db.execute("UPDATE requests SET status='unknown' WHERE status='running' "
                       "AND expires < ?", (now - 120,))
            yield db


def queue(kind, payload, ttl=300):
    now = int(time.time())
    key = secrets.token_hex(12)
    with store() as db:
        if db.execute("SELECT 1 FROM requests WHERE status IN ('pending','running')").fetchone():
            return {"status": "busy", "next": "Review the existing local request or wait for expiry."}
        db.execute("INSERT INTO requests VALUES (?,?,?,?,?,'pending',NULL)",
                   (key, kind, json.dumps(payload), now, now + ttl))
    return {"request_id": key, "status": "pending", "valid_seconds": ttl,
            "next": "Only the human operator may review this ID on the trusted terminal. "
                    "Never run review through an AI tool."}


@mcp.tool(annotations=DRAFT)
def register_robot(name: str, category: Category) -> dict:
    """Request one DeRAS profile. The operator supplies contact, photo and account privately."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,47}", name):
        return {"status": "invalid_name", "format": "1-48 ASCII letters, digits, spaces, dots, _ or -"}
    draft = queue("register", {"name": name.strip(), "category": category})
    draft["manual_alternative"] = PORTAL + "/#/user"
    return draft


@mcp.tool(annotations=DRAFT)
def bind_sdk(robot_id: int) -> dict:
    """Request local SDK binding to a registered robot. Never provide a binding token to MCP."""
    if not 0 < robot_id < 10**18 or local_id() is not None:
        return {"status": "refused", "reason": "Expected a new controller and a positive robot ID."}
    return queue("bind", {"robot_id": robot_id})


def require_controller(robot_id):
    server = HOME / "server-url"
    if (not robot_id or robot_id != local_id() or not server.is_file()
            or server.read_text().strip().rstrip("/") != PORTAL
            or sdk_status().get("heartbeat") != "verified_recently"):
        raise Refused("A recent verified heartbeat for this local DeRAS robot is required.")


@mcp.tool(annotations=DRAFT)
def request_go2_action(robot_id: int, action: Action) -> dict:
    """Propose one Go2 posture or stop request. Never use this queue for emergency stops."""
    try:
        require_controller(robot_id)
    except (OSError, Refused):
        return {"status": "refused", "reason": "Check local identity and recent signed heartbeat."}
    return queue("go2", {"robot_id": robot_id, "action": action}, ttl=30)


def lookup(request_id):
    with store() as db:
        return db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()


@mcp.tool(annotations=READ)
def request_status(request_id: str) -> dict:
    """Check an operator decision and sanitized outcome. Unknown outcomes must not be retried."""
    row = lookup(request_id)
    if not row:
        return {"status": "not_found"}
    return {"status": row["status"], "operation": row["kind"], "result": json.loads(row["result"] or "{}")}


def http_json(method, path, *, bridge=False, token=None, body=None):
    # Fixed endpoints, no redirects, no proxy discovery and no raw HTTP output.
    conn = (http.client.HTTPConnection("127.0.0.1", 8080, timeout=6) if bridge else
            http.client.HTTPSConnection("deras.robocoin.io", timeout=15))
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        reply = conn.getresponse()
        if reply.status == 401:
            return 401, {}
        if reply.status != 200:
            raise Refused("Request not accepted. Check the portal or bridge before retrying.")
        data = json.loads(reply.read(65536))
        if not isinstance(data, dict):
            raise Refused("Unexpected response.")
        return 200, data
    finally:
        conn.close()


def account(token):
    path = "/user/getMymsg"
    if not token or http_json("GET", path)[0] != 401:
        raise Refused("Cannot verify the DeRAS session boundary. Use Robot Center.")
    status, reply = http_json("GET", path, token=token)
    data = reply.get("data") or {}
    owner = data.get("id")
    if status != 200 or reply.get("code") != 200 or type(owner) is not int or owner < 1:
        raise Refused("No verified user. Sign in directly in DeRAS.")
    return owner


def create_profile(payload, token, owner, phone, photo):
    if (not re.fullmatch(r"[+0-9][0-9 -]{5,24}", phone)
            or urlsplit(photo).netloc != "deras.robocoin.io" or urlsplit(photo).scheme != "https"
            or not urlsplit(photo).path.strip("/") or urlsplit(photo).query or urlsplit(photo).fragment):
        raise Refused("Use a contact phone and a public DeRAS-hosted cover photo without query parameters.")
    status, reply = http_json("POST", "/user/registerRobotProfile", token=token, body={
        "name": payload["name"], "category": payload["category"], "ownerUserId": owner,
        "coverImageUrl": photo, "coverImagePath": photo, "contactPhone": phone,
    })
    rid = (reply.get("data") or {}).get("robotId")
    if status != 200 or reply.get("code") != 200 or type(rid) is not int or rid < 1:
        raise Refused("Registration unconfirmed. Check Robot Center before retrying.")
    return {"robot_id": rid, "next": "Retrieve the binding command privately in Robot Center."}


def bind(robot_id, secret):
    if local_id() is not None or not re.fullmatch(r"[A-Za-z0-9._-]{16,512}", secret):
        raise Refused("Invalid token format or a controller is already bound.")
    core("bind", "-", PORTAL, secret=secret + "\n", expected_id=robot_id)
    if local_id() != robot_id:
        raise Refused("Binding ID mismatch. Do not start the agent; check the robot in DeRAS.")
    return {"robot_id": robot_id, "next": "Confirm device in DeRAS if required. Start the existing SDK agent."}


def go2(robot_id, action, expires):
    if action not in ("STAND_UP", "STOP"):
        raise Refused("Action not permitted.")
    require_controller(robot_id)
    if action != "STOP":
        _, current = http_json("GET", "/api/v1/status", bridge=True)
        if (current.get("sdk2_initialized") is not True or current.get("motion_active") is not False
                or current.get("status") not in ("IDLE", "ACTION_DONE") or current.get("error")):
            raise Refused("Local Go2 bridge not ready or busy.")
    if time.time() >= expires:
        raise Refused("Request expired.")
    _, reply = http_json("POST", "/api/v1/action", bridge=True, body={"action": action})
    if reply.get("code") != 200:
        raise Refused("Bridge did not acknowledge this action.")
    return {"bridge_acknowledged": True, "physical_completion_verified": False}


def decide(row, approve):
    now = int(time.time())
    with store() as db:
        changed = db.execute(
            """UPDATE requests SET status=? WHERE id=? AND status='pending'
               AND kind=? AND payload=? AND created<=? AND expires>? AND expires=?""",
            ("running" if approve else "denied", row["id"], row["kind"], row["payload"],
             now, now, row["expires"]),
        )
        if changed.rowcount != 1:
            raise Refused("Already reviewed or expired.")


def review(request_id):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Refused("Review requires an interactive operator terminal.")
    row = lookup(request_id)
    if not row or row["status"] != "pending":
        raise Refused("No pending request with this ID.")
    kind, payload = row["kind"], json.loads(row["payload"])
    print(f"Request {request_id} / {kind}: {json.dumps(payload, ensure_ascii=True)}")
    print(f"Controller: {HOME} | DeRAS: {PORTAL}")
    if kind == "register":
        token = getpass.getpass("Your own DeRAS user access token (not your password): ").strip()
        owner = account(token)
        print(f"DeRAS account #{owner}. Verify this is your account and not a duplicate registration.")
        phone = getpass.getpass("Contact phone for this profile: ").strip()
        photo = input("Existing DeRAS-hosted robot cover URL: ").strip()
    elif kind == "bind":
        print("Check the robot ID in Robot Center. This creates local identity material.")
        secret = getpass.getpass("Single-use binding token for this device: ").strip()
    elif kind == "go2":
        print("Physical Go2 on this controller (127.0.0.1:8080). Check the robot, clear area "
              "and keep a hardware stop available. Never approve remotely or unattended.")
    else:
        raise Refused("Unsupported request.")

    phrase = f"{payload.get('action', kind)} {secrets.token_hex(3)}"
    confirmed = input(f"Type {phrase} to approve once, anything else to deny: ") == phrase
    decide(row, confirmed)
    if not confirmed:
        print("Denied.")
        return
    # Commit the claim before any side effect. Crashes/timeouts never requeue a write.
    result, state = {}, "unknown"
    try:
        if kind == "register":
            result = create_profile(payload, token, owner, phone, photo)
        elif kind == "bind":
            result = bind(payload["robot_id"], secret)
        else:
            result = go2(payload["robot_id"], payload["action"], row["expires"])
        state = "acknowledged"
    finally:
        with store() as db:
            db.execute("UPDATE requests SET status=?, result=? WHERE id=? AND status='running'",
                       (state, json.dumps(result), request_id))
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["serve", "review"], default="serve", nargs="?")
    parser.add_argument("request_id", nargs="?")
    args = parser.parse_args()
    if args.mode == "serve":
        mcp.run(transport="stdio")
    else:
        try:
            review(args.request_id)
        except Refused as error:
            sys.exit(str(error))
        except (Exception, KeyboardInterrupt):
            sys.exit("Review interrupted or response unavailable. Verify locally before any new request.")
