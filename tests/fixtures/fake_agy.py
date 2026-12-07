"""Fake `agy acp` for offline tests: a minimal ACP agent (JSON-RPC 2.0, one object per line on stdio).

FAKE_AGY_MODE picks the behaviour: ok, permission, warning, auth, hang, logout_fail. FAKE_AGY_LOG
receives one JSON line per message read, after a {"pid", "cwd", "argv"} start record.
Shapes follow agy 1.5.25.
"""
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_AGY_MODE", "ok")
MODELS = {
    "availableModels": [
        {"modelId": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
        {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
    ],
    "currentModelId": "gemini-4-hydrogen-high",
}
WARNING = "\n⚠ You do not have a valid license of this product. Contact your administrator. (#3501)\n"


def log(record):
    with open(os.environ["FAKE_AGY_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def receive():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    log(message)
    return message


def error(request_id, code, message):
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def update(body):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1", "update": body}})


def prompt():
    if MODE == "hang":
        time.sleep(3600)
    if MODE == "permission":
        send({"jsonrpc": "2.0", "id": "p1", "method": "session/request_permission", "params": {
            "sessionId": "s1", "toolCall": {"toolCallId": "t1", "title": "Write file"},
            "options": [{"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                        {"optionId": "deny", "kind": "reject_once", "name": "Reject"}]}})
        receive()
        send({"jsonrpc": "2.0", "id": "f1", "method": "fs/read_text_file",
              "params": {"sessionId": "s1", "path": "/etc/hostname"}})
        receive()
    update({"sessionUpdate": "usage_update", "used": 10, "size": 1000})
    update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
    for text in [WARNING] if MODE == "warning" else ["Hello ", "from agy"]:
        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})
    return {"stopReason": "end_turn"}


log({"pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv[1:]})
while True:
    message = receive()
    if "method" not in message:
        continue  # a reply to one of our requests, already logged
    method, request_id, params = message["method"], message.get("id"), message.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"auth": {"logout": True}}, "authMethods": []}
    elif method == "logout":
        if MODE == "logout_fail":
            error(request_id, -32603, "Internal error")
            continue
        result = {}
    elif method == "session/new":
        if MODE == "auth":
            error(request_id, -32000, "Authentication required")
            continue
        send({"jsonrpc": "2.0", "id": request_id, "result": {"sessionId": "s1", "models": MODELS}})
        update({"sessionUpdate": "available_commands_update", "availableCommands": []})
        continue
    elif method == "session/set_model":
        if params.get("modelId") not in [m["modelId"] for m in MODELS["availableModels"]]:
            error(request_id, -32602, "Unknown model ID: %s" % params.get("modelId"))
            continue
        result = {}
    elif method == "session/prompt":
        result = prompt()
    else:
        error(request_id, -32601, "Method not found")
        continue
    send({"jsonrpc": "2.0", "id": request_id, "result": result})
