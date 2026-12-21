import os
import sys
import copy
import json
import time
import uuid
import ssl
import re
import logging
import asyncio
import urllib.request
import urllib.parse
import urllib.error
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Request, Header, HTTPException, Depends
from fastapi.responses import StreamingResponse, JSONResponse

logger = logging.getLogger("AntigravityGateway")

router = APIRouter(prefix="/v1", tags=["Antigravity API Gateway"])

from dotenv import load_dotenv
load_dotenv()

FALLBACK_THOUGHT_SIGNATURE = "EnMKcQFpFH0THGK4maCY0L0/hcIL8KCaU7AvaZucmekD54tt6ei57DUe7QUcDSdoxvHo/nT0AyiEZpTtyUxpO8hdpGRQnV6DnROv0ll7eS+cCFYmSxDcelly7P6ITpkz/NX5eJS4TeDhRdKfhgOopt/asQ/D"
THOUGHT_SIG_CACHE: Dict[str, str] = {}
TOOL_CALL_NAME_CACHE: Dict[str, str] = {}
# Cache upstream 404 (not-yet-provisioned model like gemini-helium) per account for 15 min
# so requests route immediately with zero extra latency while auto-upgrading once Google enables it.
MODEL_404_CACHE: Dict[str, float] = {}
MODEL_404_TTL_SECONDS = 900


def sanitize_parameters_schema(schema: Any, root_defs: Optional[dict] = None) -> dict:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    if root_defs is None:
        root_defs = {}
        for d_key in ("definitions", "$defs", "defs"):
            if d_key in schema and isinstance(schema[d_key], dict):
                root_defs.update(schema[d_key])

    cleaned = {}
    for k, v in schema.items():
        if k == "$ref" and isinstance(v, str):
            ref_name = v.split("/")[-1]
            if ref_name in root_defs:
                resolved = sanitize_parameters_schema(root_defs[ref_name], root_defs)
                cleaned.update(resolved)
            else:
                cleaned["type"] = "string"
            continue

        if k.startswith("$") or k in ("definitions", "defs"):
            continue

        if not k or not isinstance(k, str):
            continue

        if k == "type":
            if isinstance(v, list):
                non_null_types = [t for t in v if t != "null"]
                cleaned["type"] = non_null_types[0] if non_null_types else "string"
                if "null" in v:
                    cleaned["nullable"] = True
            elif isinstance(v, str):
                cleaned["type"] = v
            else:
                cleaned["type"] = "string"
            continue

        if k == "properties" and isinstance(v, dict):
            props = {}
            for pk, pv in v.items():
                if not pk or not isinstance(pk, str):
                    continue
                if isinstance(pv, dict):
                    props[pk] = sanitize_parameters_schema(pv, root_defs)
                else:
                    props[pk] = {"type": "string"}
            cleaned["properties"] = props
            continue

        if k == "items":
            if isinstance(v, dict):
                cleaned["items"] = sanitize_parameters_schema(v, root_defs)
            elif isinstance(v, list) and v:
                cleaned["items"] = sanitize_parameters_schema(v[0], root_defs)
            else:
                cleaned["items"] = {"type": "string"}
            continue

        if k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            cleaned[k] = [sanitize_parameters_schema(sub, root_defs) for sub in v if isinstance(sub, dict)]
            continue

        if isinstance(v, dict):
            cleaned[k] = sanitize_parameters_schema(v, root_defs)
        elif isinstance(v, list):
            cleaned[k] = [sanitize_parameters_schema(x, root_defs) if isinstance(x, dict) else x for x in v]
        else:
            cleaned[k] = v

    if "type" not in cleaned:
        cleaned["type"] = "object"

    if "required" in cleaned and isinstance(cleaned["required"], list):
        props = cleaned.get("properties", {})
        cleaned["required"] = [r for r in cleaned["required"] if r in props]
        if not cleaned["required"]:
            del cleaned["required"]

    return cleaned

# Master Token configuration
ANTIGRAVITY_MASTER_KEY = os.getenv("ANTIGRAVITY_MASTER_KEY", "sk-antigravity-master-roman")

# Antigravity Pro Session Credentials (Roman Aleksieiev)
OAUTH_CLIENT_ID = os.getenv("ANTIGRAVITY_CLIENT_ID", "")
OAUTH_CLIENT_SECRET = os.getenv("ANTIGRAVITY_CLIENT_SECRET", "")
OAUTH_REFRESH_TOKEN = os.getenv("ANTIGRAVITY_REFRESH_TOKEN", "")

CASCADE_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-4-hydrogen-sonar"),
    "gemini-3.8-flash-tiered",
    "gemini-3-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash"
]

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

from account_manager import get_account_manager

token_cache = {
    "access_token": None,
    "expires_at": 0
}


def get_active_access_token() -> str:
    # 1. Try to get token from AccountManager's active or ready account
    try:
        account_mgr = get_account_manager()
        if account_mgr:
            active_acc = account_mgr.get_active_account()
            if active_acc:
                tok = account_mgr.get_access_token_for_account(active_acc, OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET)
                if tok:
                    return tok
    except Exception as e:
        logger.warning("AccountManager active token lookup notice: %s", e)

    # 2. Fallback to token_cache / OAUTH_REFRESH_TOKEN
    now = time.time()
    if token_cache["access_token"] and now < (token_cache["expires_at"] - 60):
        return token_cache["access_token"]

    if not OAUTH_REFRESH_TOKEN:
        if token_cache["access_token"]:
            return token_cache["access_token"]
        raise RuntimeError("No Antigravity Pro OAuth credentials configured")

    data = urllib.parse.urlencode({
        "client_id": OAUTH_CLIENT_ID,
        "client_secret": OAUTH_CLIENT_SECRET,
        "refresh_token": OAUTH_REFRESH_TOKEN,
        "grant_type": "refresh_token"
    }).encode("utf-8")

    last_refresh_err = None
    for attempt in range(3):
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
        try:
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as r:
                res = json.loads(r.read().decode("utf-8"))
                tok = res.get("access_token")
                exp = res.get("expires_in", 3600)
                if not tok:
                    raise RuntimeError("Empty access_token in OAuth response")
                token_cache["access_token"] = tok
                token_cache["expires_at"] = time.time() + exp
                logger.info("Refreshed Antigravity Pro token (expires in %ds)", exp)

                try:
                    from pathlib import Path
                    fallback_email = os.getenv("ANTIGRAVITY_ACCOUNT_EMAIL", "xjanowskiy@gmail.com")
                    for p in [Path("/root/.gemini/antigravity-cli/antigravity-oauth-token"), Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"]:
                        p.parent.mkdir(parents=True, exist_ok=True)
                        tok_data = {
                            "token": {
                                "access_token": tok,
                                "token_type": "Bearer",
                                "refresh_token": OAUTH_REFRESH_TOKEN,
                                "expiry": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + exp))
                            },
                            "auth_method": "consumer",
                            "account": fallback_email
                        }
                        p.write_text(json.dumps(tok_data, indent=2), encoding="utf-8")
                except Exception as pe:
                    logger.warning("Could not write token file: %s", pe)

                return tok
        except urllib.error.HTTPError as he:
            last_refresh_err = he
            if he.code in (400, 401, 403):
                break
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))
        except Exception as e:
            last_refresh_err = e
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))

    logger.error("Token refresh error: %s", last_refresh_err)
    if token_cache["access_token"]:
        return token_cache["access_token"]
    raise RuntimeError(f"Antigravity auth failed: {last_refresh_err}")


def verify_auth(request: Request, authorization: Optional[str] = Header(None), x_api_key: Optional[str] = Header(None)):
    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:].strip()
    elif x_api_key:
        token = x_api_key.strip()
    elif "key" in request.query_params:
        token = request.query_params["key"].strip()

    if not token or token != ANTIGRAVITY_MASTER_KEY:
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": "Invalid Antigravity Master Token. Pass 'Authorization: Bearer sk-antigravity-master-roman' or 'x-api-key'.",
                    "type": "authentication_error"
                }
            }
        )
    return True


def _sanitize_system_tags(text: str) -> str:
    if not text:
        return text
    # Google cloudcode-pa rejects literal `<user_profile ...>` XML tags with HTTP 429 RESOURCE_EXHAUSTED
    text = re.sub(r"<\s*user_profile(?:\s+[^>]*)?>", "[User Profile]", text, flags=re.IGNORECASE)
    text = re.sub(r"<\s*/\s*user_profile\s*>", "[/User Profile]", text, flags=re.IGNORECASE)
    return text


def convert_anthropic_to_gemini(req_data: dict) -> dict:
    messages = req_data.get("messages", [])
    system = req_data.get("system")
    tools = req_data.get("tools")

    raw_contents = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        g_role = "user" if role == "user" else "model"

        parts = []
        if isinstance(content, str):
            if content.strip():
                parts.append({"text": content})
        elif isinstance(content, list):
            for block in content:
                b_type = block.get("type")
                if b_type == "text":
                    txt = block.get("text", "")
                    if txt:
                        parts.append({"text": txt})
                elif b_type == "tool_use":
                    call_id = block.get("id")
                    fn_name = block.get("name")
                    sig = THOUGHT_SIG_CACHE.get(call_id) or THOUGHT_SIG_CACHE.get(fn_name) or FALLBACK_THOUGHT_SIGNATURE
                    parts.append({
                        "functionCall": {
                            "name": fn_name,
                            "args": block.get("input") or {}
                        },
                        "thoughtSignature": sig
                    })
                elif b_type == "tool_result":
                    res_content = block.get("content", "")
                    if isinstance(res_content, list):
                        res_content = " ".join([c.get("text", "") for c in res_content if isinstance(c, dict) and c.get("type") == "text"])
                    parts.append({
                        "functionResponse": {
                            "name": block.get("name") or "tool_result",
                            "response": {"output": str(res_content)}
                        }
                    })

        if parts:
            raw_contents.append({"role": g_role, "parts": parts})

    sanitized_contents = []
    last_role = None
    for c in raw_contents:
        if c["role"] == last_role and sanitized_contents:
            sanitized_contents[-1]["parts"].extend(c["parts"])
        else:
            sanitized_contents.append(c)
            last_role = c["role"]

    if not sanitized_contents:
        sanitized_contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

    payload = {"contents": sanitized_contents}

    if system:
        sys_text = ""
        if isinstance(system, list):
            sys_text = "\n".join([b.get("text", "") for b in system if isinstance(b, dict) and b.get("text")])
        elif isinstance(system, str):
            sys_text = system
        if sys_text:
            payload["systemInstruction"] = {"parts": [{"text": _sanitize_system_tags(sys_text)}]}

    if tools:
        declarations = []
        for t in tools:
            name = t.get("name")
            desc = t.get("description", "")
            schema = t.get("input_schema", {})
            if name:
                declarations.append({
                    "name": name,
                    "description": desc,
                    "parameters": sanitize_parameters_schema(schema)
                })
        if declarations:
            payload["tools"] = [{"functionDeclarations": declarations}]
            tc = req_data.get("tool_choice") or {}
            tc_type = tc.get("type", "auto") if isinstance(tc, dict) else "auto"
            if tc_type == "any":
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
            elif tc_type == "tool" and tc.get("name"):
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [tc.get("name")]}}
            else:
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}

    return payload


def convert_openai_to_gemini(req_data: dict) -> dict:
    raw_tools = req_data.get("tools") or []
    if not raw_tools and "functions" in req_data:
        raw_tools = [{"type": "function", "function": f} for f in req_data["functions"]]

    declarations = []
    for t in raw_tools:
        fn = t.get("function") if (isinstance(t, dict) and t.get("type") == "function") else t
        if isinstance(fn, dict) and fn.get("name"):
            raw_params = fn.get("parameters") or {"type": "object", "properties": {}}
            declarations.append({
                "name": fn.get("name"),
                "description": fn.get("description", ""),
                "parameters": sanitize_parameters_schema(raw_params)
            })

    messages = req_data.get("messages", [])
    raw_contents = []
    system_text = ""

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")

        if role in ("system", "developer"):
            if isinstance(content, str):
                system_text += f"\n{content}"
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("text"):
                        system_text += f"\n{part.get('text')}"
            continue

        if role == "user":
            parts = []
            if isinstance(content, str) and content.strip():
                parts.append({"text": _sanitize_system_tags(content)})
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        p_type = part.get("type")
                        if p_type == "text" and part.get("text"):
                            parts.append({"text": _sanitize_system_tags(part["text"])})
                        elif p_type == "image_url":
                            img_info = part.get("image_url", {})
                            img_url = img_info.get("url", "")
                            if img_url.startswith("data:"):
                                try:
                                    header, b64 = img_url.split(",", 1)
                                    mime = header.split(";")[0].replace("data:", "")
                                    parts.append({
                                        "inlineData": {
                                            "mimeType": mime,
                                            "data": b64
                                        }
                                    })
                                except Exception:
                                    pass
            if parts:
                raw_contents.append({"role": "user", "parts": parts})

        elif role == "assistant":
            parts = []
            if isinstance(content, str) and content.strip():
                parts.append({"text": content})
            tool_calls = msg.get("tool_calls") or []
            for tc in tool_calls:
                fn = tc.get("function", {})
                fn_name = fn.get("name")
                args_raw = fn.get("arguments", {})
                if isinstance(args_raw, str):
                    try:
                        args = json.loads(args_raw)
                    except Exception:
                        args = {"raw": args_raw}
                elif isinstance(args_raw, dict):
                    args = args_raw
                else:
                    args = {}

                tc_id = tc.get("id")
                if tc_id and fn_name:
                    TOOL_CALL_NAME_CACHE[tc_id] = fn_name
                sig = THOUGHT_SIG_CACHE.get(tc_id) or THOUGHT_SIG_CACHE.get(fn_name) or FALLBACK_THOUGHT_SIGNATURE
                parts.append({
                    "functionCall": {
                        "name": fn_name,
                        "args": args
                    },
                    "thoughtSignature": sig
                })
            if parts:
                raw_contents.append({"role": "model", "parts": parts})

        elif role in ("tool", "function"):
            name = msg.get("name")
            tool_call_id = msg.get("tool_call_id")
            if not name and tool_call_id:
                name = TOOL_CALL_NAME_CACHE.get(tool_call_id)
                if not name:
                    for prev_msg in messages:
                        for prev_tc in (prev_msg.get("tool_calls") or []):
                            if prev_tc.get("id") == tool_call_id:
                                name = prev_tc.get("function", {}).get("name")
                                break
                        if name:
                            break
            if not name:
                name = "tool"

            content_str = str(content) if content is not None else ""
            try:
                content_obj = json.loads(content_str)
                if not isinstance(content_obj, dict):
                    content_obj = {"result": content_obj}
            except Exception:
                content_obj = {"result": content_str}

            raw_contents.append({
                "role": "user",
                "parts": [{
                    "functionResponse": {
                        "name": name,
                        "response": content_obj
                    }
                }]
            })

    sanitized_contents = []
    last_role = None
    for c in raw_contents:
        if c["role"] == last_role and sanitized_contents:
            sanitized_contents[-1]["parts"].extend(c["parts"])
        else:
            sanitized_contents.append(c)
            last_role = c["role"]

    if not sanitized_contents:
        sanitized_contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

    payload = {"contents": sanitized_contents}
    if system_text.strip():
        payload["systemInstruction"] = {"parts": [{"text": _sanitize_system_tags(system_text.strip())}]}

    gen_cfg = {}
    if req_data.get("temperature") is not None:
        gen_cfg["temperature"] = req_data["temperature"]
    if req_data.get("top_p") is not None:
        gen_cfg["topP"] = req_data["top_p"]
    if req_data.get("max_tokens") is not None:
        gen_cfg["maxOutputTokens"] = req_data["max_tokens"]
    effort = str(req_data.get("reasoning_effort") or "").strip().upper()
    if effort == "XHIGH":
        effort = "HIGH"
    if effort in ("LOW", "MEDIUM", "HIGH"):
        gen_cfg["thinkingConfig"] = {"thinkingLevel": effort}
    if gen_cfg:
        payload["generationConfig"] = gen_cfg

    if declarations:
        payload["tools"] = [{"functionDeclarations": declarations}]
        raw_tc = req_data.get("tool_choice") or "auto"
        if isinstance(raw_tc, str):
            mode_map = {
                "auto": "AUTO",
                "none": "NONE",
                "required": "ANY",
                "any": "ANY"
            }
            payload["toolConfig"] = {
                "functionCallingConfig": {
                    "mode": mode_map.get(raw_tc.lower(), "AUTO")
                }
            }
        elif isinstance(raw_tc, dict):
            target_fn = raw_tc.get("function", {}).get("name") or raw_tc.get("name")
            cfg = {"mode": "ANY"}
            if target_fn:
                cfg["allowedFunctionNames"] = [target_fn]
            payload["toolConfig"] = {"functionCallingConfig": cfg}

    return payload


def execute_via_antigravity_engine(req_data: dict, requested_model: str) -> Optional[dict]:
    import shutil
    import subprocess
    import re
    from pathlib import Path

    agentapi_cmd = None
    subcommand_prefix = []
    candidates = [
        ("/usr/local/bin/language_server", ["agentapi"]),
        ("/usr/local/bin/agentapi", []),
        (r"C:\Users\555\AppData\Local\Programs\antigravity\resources\bin\language_server.exe", ["agentapi"]),
        (r"C:\Users\555\.gemini\antigravity\bin\agentapi.bat", []),
        ("agentapi", []),
        ("agy", [])
    ]
    for cand, prefix in candidates:
        if Path(cand).exists() or shutil.which(cand):
            agentapi_cmd = cand
            subcommand_prefix = prefix
            break

    if not agentapi_cmd:
        return None

    messages = req_data.get("messages", [])
    if not messages:
        return None

    system_text = ""
    conversation_lines = []
    
    # Process tools and legacy functions
    raw_tools = req_data.get("tools") or []
    if not raw_tools and "functions" in req_data:
        raw_tools = [{"type": "function", "function": f} for f in req_data["functions"]]

    tool_specs = []
    for t in raw_tools:
        if isinstance(t, dict):
            fn = t.get("function") if t.get("type") == "function" else t
            if isinstance(fn, dict) and fn.get("name"):
                tool_specs.append({
                    "name": fn.get("name"),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {})
                })

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "system":
            system_text += f"\n{content}"
        elif role == "user":
            conversation_lines.append(f"User: {content}")
        elif role == "assistant":
            if content:
                conversation_lines.append(f"Assistant: {content}")
            tc_list = msg.get("tool_calls") or []
            for tc in tc_list:
                fn = tc.get("function", {})
                conversation_lines.append(f"Assistant called tool {fn.get('name')}({fn.get('arguments')})")
        elif role in ("tool", "function"):
            conversation_lines.append(f"Tool {msg.get('name', 'result')}: {content}")

    if tool_specs:
        tool_descriptions = json.dumps(tool_specs, ensure_ascii=False, indent=2)
        raw_tc = req_data.get("tool_choice") or "auto"
        choice_note = ""
        if isinstance(raw_tc, str) and raw_tc.lower() in ("required", "any"):
            choice_note = "You MUST invoke one of the available functions."
        elif isinstance(raw_tc, dict):
            req_fn = raw_tc.get("function", {}).get("name") or raw_tc.get("name")
            if req_fn:
                choice_note = f"You MUST invoke the function '{req_fn}'."

        system_text += (
            f"\n\n[AVAILABLE TOOLS]\n{tool_descriptions}\n"
            f"{choice_note}\n"
            "To call a tool, you MUST respond ONLY with a JSON object in this exact format:\n"
            "```json\n"
            '{"name": "tool_name", "arguments": {"param1": "value"}}\n'
            "```\n"
            "Do NOT include any commentary, explanations, or greeting before or after the JSON."
        )
    else:
        system_text += "\n\nAnswer the user directly and concisely in plain text. Do NOT call any tools or output JSON."

    last_user_prompt = conversation_lines[-1] if conversation_lines else "Hello"
    if len(conversation_lines) > 1:
        history_context = "\n".join(conversation_lines[:-1])
        full_prompt = f"{history_context}\n\n{last_user_prompt}"
    else:
        full_prompt = last_user_prompt

    m_flag = "flash"
    if "pro" in requested_model.lower():
        m_flag = "pro"
    elif "lite" in requested_model.lower():
        m_flag = "flash_lite"

    cmd = [agentapi_cmd] + subcommand_prefix + ["new-conversation", f"--model={m_flag}"]
    if system_text.strip():
        cmd.extend([f"System Instructions:\n{system_text.strip()}\n\n{full_prompt}"])
    else:
        cmd.extend([full_prompt])

    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=35)
        if res.returncode != 0:
            logger.warning(f"agentapi returned {res.returncode}: {res.stderr}")
            return None

        convo_id = None
        try:
            data = json.loads(res.stdout)
            convo_id = data["response"]["newConversation"]["conversationId"]
        except Exception:
            m = re.search(r'"conversationId":\s*"([^"]+)"', res.stdout)
            if m:
                convo_id = m.group(1)

        if not convo_id:
            return None

        search_dirs = [
            Path.home() / ".gemini" / "antigravity" / "brain" / convo_id / ".system_generated" / "logs" / "transcript.jsonl",
            Path("/root/.gemini/antigravity/brain") / convo_id / ".system_generated" / "logs" / "transcript.jsonl"
        ]

        start_wait = time.time()
        while time.time() - start_wait < 30:
            for p in search_dirs:
                if p.exists() and p.stat().st_size > 50:
                    text = p.read_text(encoding="utf-8")
                    lines = [l for l in text.strip().split("\n") if l.strip()]
                    for l in lines:
                        try:
                            step = json.loads(l)
                            if step.get("source") == "MODEL":
                                tool_calls = []
                                model_content = step.get("content") or ""

                                if tool_specs:
                                    # 1. Native Antigravity tool_calls in transcript
                                    if step.get("tool_calls"):
                                        for tc in step.get("tool_calls"):
                                            fn_name = tc.get("name", "")
                                            fn_args = tc.get("args") or {}
                                            args_str = json.dumps(fn_args, ensure_ascii=False) if isinstance(fn_args, (dict, list)) else str(fn_args)
                                            tool_calls.append({
                                                "id": f"call_{uuid.uuid4().hex[:20]}",
                                                "type": "function",
                                                "function": {
                                                    "name": fn_name,
                                                    "arguments": args_str
                                                }
                                            })

                                    # 2. Check JSON tool call in content
                                    if not tool_calls and model_content.strip():
                                        content_stripped = model_content.strip()
                                        extracted_json = None

                                        fence_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', content_stripped, re.DOTALL)
                                        if fence_match:
                                            try:
                                                extracted_json = json.loads(fence_match.group(1))
                                            except Exception:
                                                pass

                                        if not extracted_json and content_stripped.startswith("{") and content_stripped.endswith("}"):
                                            try:
                                                extracted_json = json.loads(content_stripped)
                                            except Exception:
                                                pass

                                        if isinstance(extracted_json, dict):
                                            fn_name = extracted_json.get("name") or extracted_json.get("tool") or extracted_json.get("function")
                                            fn_args = extracted_json.get("arguments")
                                            if fn_args is None:
                                                fn_args = extracted_json.get("parameters") or extracted_json.get("args") or {}

                                            if fn_name and isinstance(fn_name, str):
                                                args_str = json.dumps(fn_args, ensure_ascii=False) if isinstance(fn_args, (dict, list)) else str(fn_args)
                                                tool_calls.append({
                                                    "id": f"call_{uuid.uuid4().hex[:20]}",
                                                    "type": "function",
                                                    "function": {
                                                        "name": fn_name,
                                                        "arguments": args_str
                                                    }
                                                })
                                                model_content = ""

                                    if tool_calls:
                                        parts = []
                                        for tc in tool_calls:
                                            try:
                                                args_obj = json.loads(tc["function"]["arguments"])
                                            except Exception:
                                                args_obj = {"raw": tc["function"]["arguments"]}
                                            parts.append({
                                                "functionCall": {
                                                    "name": tc["function"]["name"],
                                                    "args": args_obj,
                                                    "id": tc["id"]
                                                }
                                            })
                                        return {
                                            "candidates": [{
                                                "content": {
                                                    "parts": parts,
                                                    "role": "model"
                                                },
                                                "finishReason": "TOOL_CALLS"
                                            }],
                                            "model": f"antigravity-{m_flag}"
                                        }
                                    elif model_content.strip():
                                        return {
                                            "candidates": [{
                                                "content": {
                                                    "parts": [{"text": model_content}],
                                                    "role": "model"
                                                },
                                                "finishReason": "STOP"
                                            }],
                                            "model": f"antigravity-{m_flag}"
                                        }
                                else:
                                    # Caller provided NO tools: return only clean text answer
                                    if model_content.strip() and not step.get("tool_calls"):
                                        return {
                                            "candidates": [{
                                                "content": {
                                                    "parts": [{"text": model_content.strip()}],
                                                    "role": "model"
                                                },
                                                "finishReason": "STOP"
                                            }],
                                            "model": f"antigravity-{m_flag}"
                                        }
                        except Exception:
                            pass
            time.sleep(0.3)
    except Exception as ex:
        logger.warning(f"Error in execute_via_antigravity_engine: {ex}")

    return None


class GatewayUpstreamError(RuntimeError):
    def __init__(self, message: str, code: int = 502, retry_after: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _compact_stale_tool_outputs(
    gemini_payload: dict,
    keep_recent_turns: int = 6,
    max_tool_chars: int = 1200,
) -> tuple[dict, bool]:
    """Trim only oversized functionResponse payloads in older turns so TPM drops without losing user/assistant memory."""
    contents = gemini_payload.get("contents")
    if not isinstance(contents, list) or len(contents) <= keep_recent_turns:
        return gemini_payload, False

    new_payload = copy.deepcopy(gemini_payload)
    new_contents = new_payload.get("contents", [])
    cutoff = len(new_contents) - keep_recent_turns
    did_compact = False

    for idx in range(cutoff):
        turn = new_contents[idx]
        if not isinstance(turn, dict):
            continue
        parts = turn.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            fr = part.get("functionResponse")
            if not isinstance(fr, dict):
                continue
            resp_obj = fr.get("response")
            try:
                serialized = json.dumps(resp_obj, ensure_ascii=False)
            except Exception:
                serialized = str(resp_obj)
            if len(serialized) > max_tool_chars:
                head_len = max_tool_chars // 2
                tail_len = max_tool_chars // 4
                fr["response"] = {
                    "result": (
                        f"[trimmed old tool output ({len(serialized)} chars)]\n"
                        f"{serialized[:head_len]}\n...\n{serialized[-tail_len:]}"
                    )
                }
                did_compact = True

    return new_payload, did_compact


def _parse_retry_after(headers: Any, default_seconds: int = 15) -> int:
    try:
        raw = headers.get("Retry-After") if headers else None
        if raw is not None:
            val = int(str(raw).strip())
            if val > 0:
                return min(val, 120)
    except Exception:
        pass
    return default_seconds


def call_gemini_backend(gemini_payload: dict, requested_model: Optional[str] = None):
    last_error = None
    account_mgr = get_account_manager()

    # Get all ready accounts from pool
    pool = account_mgr.get_ready_accounts() if account_mgr else []
    if not pool and account_mgr and account_mgr.accounts:
        pool = account_mgr.accounts

    max_account_attempts = max(1, len(pool))
    working_payload = gemini_payload
    compacted_once = False

    for acc_idx in range(max_account_attempts):
        current_account = pool[acc_idx] if pool else None
        access_token = None

        if current_account and account_mgr:
            access_token = account_mgr.get_access_token_for_account(current_account, OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET)

        if not access_token:
            try:
                access_token = get_active_access_token()
            except Exception as te:
                logger.warning("OAuth token notice: %s", te)

        if not access_token:
            continue

        default_chain = [
            "gemini-4-hydrogen-sonar",
            "gemini-3.8-flash-tiered",
            "gemini-3-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash",
        ]
        image_chain = [
            "gemini-nano-banana-3",
            "gemini-3.1-flash-image",
        ]
        exact_upstream_models = {
            "gemini-4-hydrogen-sonar",
            "gemini-3.8-flash-tiered",
            "gemini-3-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash",
            "gemini-2.5-flash-thinking",
            "gemini-nano-banana-3",
            "gemini-3.1-flash-image",
        }
        models_to_try = list(default_chain)
        preferred_thinking_level = None
        if requested_model:
            rm = requested_model.strip().lower()
            if rm in ("gemini-nano-banana-3", "nano-banana-3", "nano-banana"):
                models_to_try = ["gemini-nano-banana-3", "gemini-3.1-flash-image"]
            elif rm in ("gemini-3.1-flash-image", "flash-image"):
                models_to_try = ["gemini-3.1-flash-image", "gemini-nano-banana-3"]
            elif "helium" in rm:
                # Auto-use native gemini-helium if/when Google enables it on this account, seamlessly falling back to Hydrogen
                models_to_try = ["gemini-helium"] + list(default_chain)
                if "low" in rm:
                    preferred_thinking_level = "LOW"
                elif "high" in rm:
                    preferred_thinking_level = "HIGH"
                else:
                    preferred_thinking_level = "MEDIUM"
            elif rm in ("gemini-4-hydrogen-medium", "gemini-4-hydrogen-med", "hydrogen-medium", "gemini-4-hydrogen"):
                models_to_try = list(default_chain)
                preferred_thinking_level = "MEDIUM"
            elif "hydrogen" in rm:
                models_to_try = list(default_chain)
                if "low" in rm:
                    preferred_thinking_level = "LOW"
                elif "high" in rm:
                    preferred_thinking_level = "HIGH"
                else:
                    preferred_thinking_level = "MEDIUM"
            elif rm in exact_upstream_models:
                models_to_try = [rm] + [m for m in default_chain if m != rm]
            elif any(k in rm for k in ("image", "banana", "dall-e")):
                models_to_try = list(image_chain)
            elif any(k in rm for k in ("gemini-4", "carbon", "neon", "argon", "pro", "opus", "gpt-4o", "sonnet", "claude")):
                models_to_try = list(default_chain)
                if "high" in rm:
                    preferred_thinking_level = "HIGH"
            elif "lite" in rm:
                models_to_try = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3-flash", "gemini-2.5-flash"]
            elif "3.8" in rm or "flash" in rm:
                models_to_try = ["gemini-3.8-flash-tiered", "gemini-4-hydrogen-sonar", "gemini-3-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash"]

        # daily-cloudcode-pa is the active endpoint for this tier; cloudcode-pa returns blanket 429 on aicode-consumers
        hosts = [
            "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
        ]
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": "antigravity/2.19.1"
        }

        quota_exhausted_on_account = False
        account_hit_transient_429 = False
        refreshed_401_once = False
        disable_thinking_for_model = False
        acc_cache_key = (current_account.get("id") if current_account else None) or "default"
        model_idx = 0
        while model_idx < len(models_to_try):
            model_name = models_to_try[model_idx]

            # Skip models recently confirmed HTTP 404 on this account (re-probed automatically every 15 min)
            cache_key = f"{acc_cache_key}:{model_name}"
            cached_404_until = MODEL_404_CACHE.get(cache_key, 0)
            if cached_404_until and time.time() < cached_404_until and model_idx < len(models_to_try) - 1:
                disable_thinking_for_model = False
                model_idx += 1
                continue

            req_payload = copy.deepcopy(working_payload)
            if disable_thinking_for_model:
                req_payload.get("generationConfig", {}).pop("thinkingConfig", None)
            elif model_name in ("gemini-4-hydrogen-sonar", "gemini-helium"):
                gc = req_payload.setdefault("generationConfig", {})
                if "thinkingConfig" not in gc:
                    gc["thinkingConfig"] = {"thinkingLevel": preferred_thinking_level or "MEDIUM"}
            elif model_name in ("gemini-nano-banana-3", "gemini-3.1-flash-image"):
                gc = req_payload.setdefault("generationConfig", {})
                gc.setdefault("responseModalities", ["IMAGE", "TEXT"])
                gc.pop("thinkingConfig", None)

            hosts_for_model = hosts
            retry_same_model = False

            for host_idx, url in enumerate(hosts_for_model):
                max_transient_attempts = 2
                for attempt in range(max_transient_attempts):
                    envelope = {
                        "project": "aicode-consumers",
                        "model": model_name,
                        "requestId": str(uuid.uuid4()),
                        "request": req_payload
                    }
                    data_bytes = json.dumps(envelope).encode("utf-8")
                    req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")
                    try:
                        with urllib.request.urlopen(req, context=SSL_CTX, timeout=90) as resp:
                            resp_json = json.loads(resp.read().decode("utf-8"))
                            actual_resp = resp_json.get("response", resp_json)
                            if not actual_resp or not actual_resp.get("candidates"):
                                logger.warning(f"Antigravity model {model_name} returned empty/no-candidates response (attempt {attempt + 1}/{max_transient_attempts})")
                                last_error = GatewayUpstreamError(f"Empty response from {model_name}", code=502)
                                if attempt < max_transient_attempts - 1:
                                    time.sleep(0.8)
                                    continue
                                break
                            MODEL_404_CACHE.pop(cache_key, None)
                            return actual_resp, model_name
                    except urllib.error.HTTPError as he:
                        err_body = ""
                        try:
                            err_body = he.read().decode("utf-8")
                        except Exception:
                            pass
                        retry_after = _parse_retry_after(he.headers, default_seconds=15) if he.code == 429 else None
                        logger.warning(f"Antigravity model {model_name} ({url.split('//')[1].split('/')[0]}) HTTP {he.code}: {err_body[:200]}")
                        last_error = GatewayUpstreamError(
                            f"HTTP {he.code} from {model_name}: {err_body[:300]}",
                            code=he.code,
                            retry_after=retry_after,
                        )
                        if he.code == 400:
                            if "thinking" in err_body.lower() and not disable_thinking_for_model and req_payload.get("generationConfig", {}).get("thinkingConfig"):
                                logger.warning(f"Thinking config rejected on {model_name}; retrying once without thinkingConfig...")
                                disable_thinking_for_model = True
                                retry_same_model = True
                                break
                            raise last_error
                        if he.code == 404:
                            # Model not provisioned on this account yet (e.g. gemini-helium); cache 15m and move immediately to next model
                            MODEL_404_CACHE[cache_key] = time.time() + MODEL_404_TTL_SECONDS
                            break
                        if he.code == 401 and not refreshed_401_once:
                            logger.warning(f"HTTP 401 on {model_name}; forcing OAuth access token refresh and retrying...")
                            refreshed_401_once = True
                            if current_account:
                                current_account["cached_access_token"] = None
                                current_account["token_expires_at"] = 0
                            token_cache["access_token"] = None
                            token_cache["expires_at"] = 0
                            new_tok = None
                            if current_account and account_mgr:
                                new_tok = account_mgr.get_access_token_for_account(current_account, OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET)
                            if not new_tok:
                                try:
                                    new_tok = get_active_access_token()
                                except Exception:
                                    new_tok = None
                            if new_tok:
                                access_token = new_tok
                                headers["Authorization"] = f"Bearer {access_token}"
                                retry_same_model = True
                                break
                        if he.code in (401, 403):
                            has_more_accounts = (acc_idx < max_account_attempts - 1)
                            logger.warning(f"Account {current_account.get('email') if current_account else 'default'} auth/verification error (HTTP {he.code}).")
                            if has_more_accounts and current_account and account_mgr:
                                account_mgr.mark_account_disabled(current_account["id"], reason=f"HTTP {he.code}")
                            quota_exhausted_on_account = True
                            break
                        if he.code == 429 or "RESOURCE_EXHAUSTED" in err_body or "quota" in err_body.lower():
                            is_hard_quota = ("individual quota reached" in err_body.lower()) or ("resets in" in err_body.lower())
                            if not is_hard_quota and not compacted_once:
                                compacted_payload, did_compact = _compact_stale_tool_outputs(working_payload)
                                compacted_once = True
                                if did_compact:
                                    logger.warning(f"Hit transient 429 on {model_name}; compacted stale old tool outputs, sleeping 2.5s and retrying {model_name} once...")
                                    working_payload = compacted_payload
                                    time.sleep(2.5)
                                    retry_same_model = True
                                    break
                            account_hit_transient_429 = True
                            has_more_accounts = (acc_idx < max_account_attempts - 1)
                            if has_more_accounts:
                                cooldown = 300 if is_hard_quota else 10
                                logger.warning(f"Account {current_account.get('email') if current_account else 'default'} hit {'hard' if is_hard_quota else 'transient'} 429. Cooldown {cooldown}s, failing over...")
                                quota_exhausted_on_account = True
                                if current_account and account_mgr:
                                    account_mgr.mark_account_quota_exhausted(current_account["id"], cooldown_seconds=cooldown)
                                break
                            else:
                                logger.warning(f"Last/only account hit 429 on {model_name}; pausing 2.0s before next fallback model...")
                                time.sleep(2.0)
                                break
                        if he.code in (500, 502, 503, 504) and attempt < max_transient_attempts - 1:
                            logger.warning(f"Transient upstream HTTP {he.code} on {model_name}; retrying in 1.0s...")
                            time.sleep(1.0)
                            continue
                        break
                    except Exception as e:
                        logger.warning(f"Antigravity model {model_name} error (attempt {attempt + 1}/{max_transient_attempts}): {e}")
                        if not isinstance(last_error, GatewayUpstreamError):
                            last_error = GatewayUpstreamError(f"Network error on {model_name}: {e}", code=502)
                        if attempt < max_transient_attempts - 1 and not isinstance(e, TimeoutError):
                            time.sleep(0.8)
                            continue
                        break
                if retry_same_model or quota_exhausted_on_account:
                    break
            if retry_same_model:
                continue
            if quota_exhausted_on_account:
                break
            disable_thinking_for_model = False
            model_idx += 1

    if last_error:
        raise last_error
    raise GatewayUpstreamError("All Antigravity accounts and models failed", code=502)



@router.get("/models", dependencies=[Depends(verify_auth)])
def list_models():
    return {
        "object": "list",
        "data": [
            {"id": "gemini-helium", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-helium-low", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-helium-medium", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-helium-high", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-4-hydrogen-sonar", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-4-hydrogen-medium", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-4-hydrogen-med", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-4-hydrogen-high", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-nano-banana-3", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3.1-flash-image", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3.8-flash-tiered", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3-flash", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3.5-flash-lite", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3.1-flash-lite", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-2.5-flash", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-2.5-flash-thinking", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-opus-5-5-high", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-opus-5-5-medium", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-opus-5-5-low", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-sonnet-5-5-high", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-sonnet-5-5-medium", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-sonnet-5-5-low", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gpt-oss-120b-medium", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3.8-flash", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "antigravity-3.8-flash", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "antigravity-3.8-pro", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gemini-3.5-flash", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "claude-3-5-sonnet-20241022", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "gpt-4o", "object": "model", "owned_by": "antigravity", "permission": []},
            {"id": "meta-muse-ai", "object": "model", "owned_by": "meta", "permission": []},
            {"id": "meta-muse-code", "object": "model", "owned_by": "meta", "permission": []}
        ]
    }


@router.post("/messages", dependencies=[Depends(verify_auth)])
async def anthropic_messages(request: Request):
    req_data = await request.json()
    stream = req_data.get("stream", False)
    requested_model = req_data.get("model", "antigravity-3.8-flash")
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"

    gemini_resp = None
    used_model = requested_model
    saved_primary_err = None

    # 1. Primary: Direct Antigravity Pro cloud endpoint
    gemini_payload = convert_anthropic_to_gemini(req_data)
    try:
        gemini_resp, used_model = await asyncio.to_thread(call_gemini_backend, gemini_payload, requested_model)
    except Exception as primary_err:
        saved_primary_err = primary_err
        logger.warning(f"Antigravity Pro cloud call notice: {primary_err}")
        # 2. Secondary fallback: Local engine
        try:
            ag_resp = await asyncio.to_thread(execute_via_antigravity_engine, req_data, requested_model)
            if ag_resp:
                gemini_resp = ag_resp
                used_model = ag_resp.get("model", requested_model)
        except Exception as ag_err:
            logger.warning(f"Antigravity engine execution notice: {ag_err}")

    if not gemini_resp:
        err_msg = "Unable to complete request with Antigravity Pro credentials"
        status_code = 502
        retry_after = None
        if saved_primary_err is not None:
            err_msg = str(saved_primary_err)
            if hasattr(saved_primary_err, 'code') and isinstance(saved_primary_err.code, int):
                status_code = saved_primary_err.code
            retry_after = getattr(saved_primary_err, 'retry_after', None)
        resp_headers = {"Retry-After": str(retry_after or 15)} if status_code == 429 else None
        return JSONResponse(
            status_code=status_code,
            headers=resp_headers,
            content={
                "type": "error",
                "error": {
                    "type": "rate_limit_error" if status_code == 429 else "api_error",
                    "message": f"Antigravity Pro gateway error: {err_msg}"
                }
            }
        )


    anthropic_content = []
    has_tool_call = False
    candidates = gemini_resp.get("candidates", [])
    if candidates:
        candidate_parts = candidates[0].get("content", {}).get("parts", [])
        for part in candidate_parts:
            tsig = part.get("thoughtSignature")
            if "text" in part:
                anthropic_content.append({"type": "text", "text": part["text"]})
            elif "functionCall" in part:
                has_tool_call = True
                fn = part["functionCall"]
                call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                anthropic_content.append({
                    "type": "tool_use",
                    "id": call_id,
                    "name": fn.get("name"),
                    "input": fn.get("args", {})
                })
                if tsig:
                    THOUGHT_SIG_CACHE[call_id] = tsig
                    THOUGHT_SIG_CACHE[fn.get("name")] = tsig

    if not anthropic_content:
        anthropic_content.append({"type": "text", "text": "OK"})

    stop_reason = "tool_use" if has_tool_call else "end_turn"

    if stream:
        async def event_generator():
            def sse(event_name, data_obj):
                return f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n"

            yield sse("message_start", {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": requested_model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 50, "output_tokens": 1}
                }
            })

            for idx, block in enumerate(anthropic_content):
                b_type = block["type"]
                if b_type == "text":
                    yield sse("content_block_start", {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {"type": "text", "text": ""}
                    })
                    yield sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {"type": "text_delta", "text": block["text"]}
                    })
                    yield sse("content_block_stop", {
                        "type": "content_block_stop",
                        "index": idx
                    })
                elif b_type == "tool_use":
                    yield sse("content_block_start", {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {
                            "type": "tool_use",
                            "id": block["id"],
                            "name": block["name"],
                            "input": {}
                        }
                    })
                    yield sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(block["input"], ensure_ascii=False)
                        }
                    })
                    yield sse("content_block_stop", {
                        "type": "content_block_stop",
                        "index": idx
                    })

            yield sse("message_delta", {
                "type": "message_delta",
                "delta": {
                    "stop_reason": stop_reason,
                    "stop_sequence": None
                },
                "usage": {"output_tokens": 25}
            })

            yield sse("message_stop", {"type": "message_stop"})

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "close",
                "Access-Control-Allow-Origin": "*"
            }
        )

    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "content": anthropic_content,
        "model": requested_model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 50,
            "output_tokens": 25
        }
    }


@router.post("/chat/completions", dependencies=[Depends(verify_auth)])
async def openai_chat_completions(request: Request):
    req_data = await request.json()
    stream = req_data.get("stream", False)
    requested_model = req_data.get("model", "antigravity-3.8-flash")
    chat_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created_ts = int(time.time())

    # Direct Route to Meta Muse Agent if model is 'meta-muse' or 'muse'
    if "muse" in requested_model.lower():
        from muse_bridge_server import _type_and_send, _wait_for_response, _ensure_muse_session, _get_response_snapshot, _is_logged_in
        user_prompt = ""
        for m in reversed(req_data.get("messages", [])):
            if m.get("role") == "user":
                c = m.get("content")
                user_prompt = c if isinstance(c, str) else str(c)
                break
        
        try:
            await _ensure_muse_session()
            before_snap = await _get_response_snapshot()
            await _type_and_send(user_prompt or "Hello")
            muse_text = await _wait_for_response(before_snap, timeout=240)
            
            if stream:
                async def muse_sse():
                    chunk_header = {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": requested_model,
                        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]
                    }
                    yield f"data: {json.dumps(chunk_header, ensure_ascii=False)}\n\n"
                    
                    if muse_text:
                        words = re.split(r'(\s+)', muse_text)
                        for w in words:
                            if not w:
                                continue
                            chunk_c = {
                                "id": chat_id,
                                "object": "chat.completion.chunk",
                                "created": created_ts,
                                "model": requested_model,
                                "choices": [{"index": 0, "delta": {"content": w}, "finish_reason": None}]
                            }
                            yield f"data: {json.dumps(chunk_c, ensure_ascii=False)}\n\n"
                            await asyncio.sleep(0.005)
                    
                    chunk_stop = {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": requested_model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                    }
                    yield f"data: {json.dumps(chunk_stop, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"

                return StreamingResponse(
                    muse_sse(),
                    media_type="text/event-stream; charset=utf-8",
                    headers={"Cache-Control": "no-cache", "Connection": "close"}
                )

            return {
                "id": chat_id,
                "object": "chat.completion",
                "created": created_ts,
                "model": requested_model,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": muse_text},
                    "finish_reason": "stop"
                }],
                "usage": {"prompt_tokens": len(user_prompt)//4, "completion_tokens": len(muse_text)//4, "total_tokens": (len(user_prompt)+len(muse_text))//4}
            }
        except Exception as me:
            logger.error(f"Muse completion failed: {me}")
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "message": f"Meta Muse Bridge error: {str(me)}",
                        "type": "muse_bridge_error",
                        "code": "500"
                    }
                }
            )

    gemini_resp = None
    used_model = requested_model
    saved_primary_err = None

    # 1. Primary: Direct Antigravity Pro cloud endpoint
    gemini_payload = convert_openai_to_gemini(req_data)
    try:
        gemini_resp, used_model = await asyncio.to_thread(call_gemini_backend, gemini_payload, requested_model)
    except Exception as primary_err:
        saved_primary_err = primary_err
        logger.warning(f"Antigravity Pro cloud call notice: {primary_err}")
        # 2. Secondary fallback: Local engine
        try:
            ag_resp = await asyncio.to_thread(execute_via_antigravity_engine, req_data, requested_model)
            if ag_resp:
                gemini_resp = ag_resp
                used_model = ag_resp.get("model", requested_model)
        except Exception as ag_err:
            logger.warning(f"Antigravity engine execution notice: {ag_err}")

    if not gemini_resp:
        err_msg = "Unable to complete request with Antigravity Pro credentials"
        status_code = 502
        retry_after = None
        if saved_primary_err is not None:
            err_msg = str(saved_primary_err)
            if hasattr(saved_primary_err, 'code') and isinstance(saved_primary_err.code, int):
                status_code = saved_primary_err.code
            retry_after = getattr(saved_primary_err, 'retry_after', None)
        logger.error(f"Antigravity completions error (HTTP {status_code}, model={requested_model}): {err_msg}")
        resp_headers = {"Retry-After": str(retry_after or 15)} if status_code == 429 else None
        return JSONResponse(
            status_code=status_code,
            headers=resp_headers,
            content={
                "error": {
                    "message": f"Antigravity Pro gateway error: {err_msg}",
                    "type": "rate_limit_error" if status_code == 429 else "api_error",
                    "code": str(status_code)
                }
            }
        )

    reply_text = ""
    tool_calls = []
    inline_images = []
    candidates = gemini_resp.get("candidates", [])
    if candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        for p in parts:
            if p.get("thought"):
                continue
            tsig = p.get("thoughtSignature")
            if "text" in p and p["text"]:
                reply_text += p["text"]
            elif "inlineData" in p and isinstance(p["inlineData"], dict):
                ind = p["inlineData"]
                b64 = ind.get("data", "")
                mime = ind.get("mimeType") or "image/png"
                if b64:
                    inline_images.append((mime, b64))
            elif "functionCall" in p:
                fc = p["functionCall"]
                fn_name = fc.get("name", "")
                fn_args = fc.get("args", {})
                call_id = fc.get("id") or f"call_{uuid.uuid4().hex[:20]}"
                TOOL_CALL_NAME_CACHE[call_id] = fn_name

                if isinstance(fn_args, str):
                    args_json_str = fn_args
                else:
                    args_json_str = json.dumps(fn_args, ensure_ascii=False)

                tool_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "arguments": args_json_str
                    }
                })
                if tsig:
                    THOUGHT_SIG_CACHE[call_id] = tsig
                    THOUGHT_SIG_CACHE[fn_name] = tsig

    if inline_images:
        img_md = "\n\n".join(f"![generated_image](data:{mime};base64,{b64})" for mime, b64 in inline_images)
        reply_text = f"{reply_text}\n\n{img_md}".strip() if reply_text else img_md

    if not reply_text and not tool_calls:
        reply_text = "OK"

    if stream:
        async def openai_sse():
            chunk_header = {
                "id": chat_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": requested_model,
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant"},
                    "finish_reason": None
                }]
            }
            yield f"data: {json.dumps(chunk_header, ensure_ascii=False)}\n\n"

            if reply_text:
                if inline_images:
                    chunk_size = 16384
                    for idx_c in range(0, len(reply_text), chunk_size):
                        chunk_content = {
                            "id": chat_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": requested_model,
                            "choices": [{
                                "index": 0,
                                "delta": {"content": reply_text[idx_c:idx_c + chunk_size]},
                                "finish_reason": None
                            }]
                        }
                        yield f"data: {json.dumps(chunk_content, ensure_ascii=False)}\n\n"
                        await asyncio.sleep(0.005)
                else:
                    words = re.split(r'(\s+)', reply_text)
                    for w in words:
                        if not w:
                            continue
                        chunk_content = {
                            "id": chat_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": requested_model,
                            "choices": [{
                                "index": 0,
                                "delta": {"content": w},
                                "finish_reason": None
                            }]
                        }
                        yield f"data: {json.dumps(chunk_content, ensure_ascii=False)}\n\n"
                        await asyncio.sleep(0.005)

            if tool_calls:
                for idx, tc in enumerate(tool_calls):
                    chunk_tc_start = {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": requested_model,
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": idx,
                                    "id": tc["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tc["function"]["name"],
                                        "arguments": ""
                                    }
                                }]
                            },
                            "finish_reason": None
                        }]
                    }
                    yield f"data: {json.dumps(chunk_tc_start, ensure_ascii=False)}\n\n"

                    chunk_tc_args = {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": requested_model,
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": idx,
                                    "function": {
                                        "arguments": tc["function"]["arguments"]
                                    }
                                }]
                            },
                            "finish_reason": None
                        }]
                    }
                    yield f"data: {json.dumps(chunk_tc_args, ensure_ascii=False)}\n\n"

            finish_reason = "tool_calls" if tool_calls else "stop"
            chunk_stop = {
                "id": chat_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": requested_model,
                "choices": [{
                    "index": 0,
                    "delta": {},
                    "finish_reason": finish_reason
                }]
            }
            yield f"data: {json.dumps(chunk_stop, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            openai_sse(),
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "Connection": "close"}
        )

    finish_reason = "tool_calls" if tool_calls else "stop"
    msg_obj = {
        "role": "assistant",
        "content": reply_text if reply_text else None
    }
    if tool_calls:
        msg_obj["tool_calls"] = tool_calls

    return {
        "id": chat_id,
        "object": "chat.completion",
        "created": created_ts,
        "model": requested_model,
        "choices": [{
            "index": 0,
            "message": msg_obj,
            "finish_reason": finish_reason
        }],
        "usage": {
            "prompt_tokens": 50,
            "completion_tokens": 25,
            "total_tokens": 75
        }
    }


def _size_to_aspect_ratio(size: Optional[str]) -> Optional[str]:
    if not size or not isinstance(size, str):
        return None
    s = size.strip().lower()
    if s in ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"):
        return s
    size_map = {
        "1024x1024": "1:1",
        "512x512": "1:1",
        "256x256": "1:1",
        "1792x1024": "16:9",
        "1536x1024": "3:2",
        "1024x1792": "9:16",
        "1024x1536": "2:3",
    }
    if s in size_map:
        return size_map[s]
    if "x" in s:
        try:
            w, h = [int(x) for x in s.split("x", 1)]
            if w > 0 and h > 0:
                if abs(w - h) < 20:
                    return "1:1"
                return "16:9" if w > h else "9:16"
        except Exception:
            pass
    return None


@router.post("/images/generations", dependencies=[Depends(verify_auth)])
async def openai_images_generations(request: Request):
    req_data = await request.json()
    prompt = (req_data.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail={"error": {"message": "prompt is required", "type": "invalid_request_error"}})

    requested_model = req_data.get("model") or "gemini-nano-banana-3"
    response_format = (req_data.get("response_format") or "b64_json").lower()
    aspect_ratio = req_data.get("aspect_ratio") or _size_to_aspect_ratio(req_data.get("size"))

    gen_cfg: Dict[str, Any] = {"responseModalities": ["IMAGE", "TEXT"]}
    if aspect_ratio:
        gen_cfg["imageConfig"] = {"aspectRatio": aspect_ratio}

    gemini_payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }

    try:
        gemini_resp, used_model = await asyncio.to_thread(call_gemini_backend, gemini_payload, requested_model)
    except Exception as err:
        status_code = getattr(err, "code", 502)
        if not isinstance(status_code, int):
            status_code = 502
        retry_after = getattr(err, "retry_after", None)
        resp_headers = {"Retry-After": str(retry_after or 15)} if status_code == 429 else None
        return JSONResponse(
            status_code=status_code,
            headers=resp_headers,
            content={
                "error": {
                    "message": f"Image generation gateway error: {err}",
                    "type": "rate_limit_error" if status_code == 429 else "api_error",
                    "code": str(status_code),
                }
            },
        )

    images_out = []
    revised_parts = []
    candidates = gemini_resp.get("candidates", [])
    if candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        for p in parts:
            if p.get("thought"):
                continue
            if "text" in p and p["text"]:
                revised_parts.append(p["text"])
            elif "inlineData" in p and isinstance(p["inlineData"], dict):
                ind = p["inlineData"]
                b64 = ind.get("data", "")
                mime = ind.get("mimeType") or "image/png"
                if b64:
                    item: Dict[str, Any] = {}
                    if response_format == "url":
                        item["url"] = f"data:{mime};base64,{b64}"
                    else:
                        item["b64_json"] = b64
                    if revised_parts:
                        item["revised_prompt"] = "\n".join(revised_parts)
                    images_out.append(item)

    if not images_out:
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"Model {used_model} returned no image data",
                    "type": "api_error",
                    "code": "502",
                }
            },
        )

    return {
        "created": int(time.time()),
        "model": used_model,
        "data": images_out,
    }
