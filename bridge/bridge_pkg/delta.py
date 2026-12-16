"""Delta parsing: user parts + tool results -> body text + attachments."""
import base64
import binascii
import json
import mimetypes
import os

from .errors import BridgeError
from .prompt_text import format_tool_result


def _attachment_item(mime, filename, data_base64):
    mime = mime or "application/octet-stream"
    kind = "image" if mime.startswith("image/") else "file"
    if not filename:
        ext = mimetypes.guess_extension(mime) or (".png" if kind == "image" else ".bin")
        filename = ("image" if kind == "image" else "file") + ext
    filename = os.path.basename(str(filename)) or "file.bin"
    return {"type": kind, "data_base64": data_base64,
            "mime_type": mime, "filename": filename}


def _file_part(part):
    """One file part {mediaType, filename, dataBase64|url} ->
    (attachment_item|None, inline_note). dataBase64 rides as a native
    Muse attachment; URL-only parts are noted inline (the bridge does
    not fetch arbitrary URLs)."""
    mime = part.get("mediaType") or part.get("mimeType") or part.get("mime_type")
    filename = part.get("filename") or part.get("name")
    data = part.get("dataBase64") or part.get("data_base64") or part.get("data")
    if isinstance(data, str) and data:
        if data.startswith("data:"):
            head, sep, payload = data[5:].partition(",")
            if sep and ";base64" in head:
                mime = mime or head.split(";")[0]
                data = payload.strip()
        try:
            base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise BridgeError(400, "file part dataBase64 is not valid base64",
                              "invalid_request")
        item = _attachment_item(mime, filename, data)
        return item, f"[{item['type']}:{item['mime_type']} {item['filename']}]"
    url = part.get("url")
    if url:
        label = filename or mime or "file"
        return None, f"[file: {label} {url}]"
    return None, f"[file omitted: {filename or mime or 'unnamed'}]"


def _output_text(output):
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    try:
        return json.dumps(output, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(output)


def parse_delta(delta):
    """Delta array -> (body_text, attachments, first_user_text).

    User entries: {role:"user", parts:[{type:"text",text} |
    {type:"file",mediaType,filename,dataBase64|url}]}. Tool entries:
    {role:"tool", results:[{toolCallId,toolName,target,output,isError,
    files:[file parts]}]} rendered named/targeted with adaptive
    fences; result files ride as native attachments like user files."""
    if not isinstance(delta, list) or not delta:
        raise BridgeError(400, "`delta` must be a non-empty array", "invalid_request")
    blocks, attachments, first_user = [], [], ""
    for entry in delta:
        if not isinstance(entry, dict):
            raise BridgeError(400, "delta entries must be objects", "invalid_request")
        role = str(entry.get("role") or "").lower()
        if role == "user":
            parts = entry.get("parts")
            if parts is None and isinstance(entry.get("text"), str):
                parts = [{"type": "text", "text": entry["text"]}]
            if not isinstance(parts, list):
                raise BridgeError(400, "user delta entry needs a `parts` array",
                                  "invalid_request")
            texts = []
            for part in parts:
                if not isinstance(part, dict):
                    texts.append(str(part))
                    continue
                ptype = str(part.get("type") or "")
                if ptype in ("text", "input_text") or (not ptype and "text" in part):
                    texts.append(str(part.get("text") or ""))
                elif ptype in ("file", "image", "input_image", "input_file"):
                    item, note = _file_part(part)
                    if item:
                        attachments.append(item)
                    texts.append(note)
                elif ptype in ("reasoning", "step-start", "step-finish"):
                    continue  # harness bookkeeping, not user content
                else:
                    texts.append(f"[{ptype or 'part'} omitted]")
            text = "\n".join(t for t in texts if t)
            if text:
                blocks.append(text)
                if not first_user:
                    first_user = text
        elif role == "tool":
            results = entry.get("results")
            if not isinstance(results, list) or not results:
                raise BridgeError(400, "tool delta entry needs a non-empty `results` array",
                                  "invalid_request")
            for res in results:
                if not isinstance(res, dict):
                    raise BridgeError(400, "tool results must be objects", "invalid_request")
                text = _output_text(res.get("output"))
                if res.get("isError"):
                    text = "[tool error]\n" + text if text else "[tool error]"
                notes = []
                for fpart in res.get("files") or []:
                    if isinstance(fpart, dict):
                        item, note = _file_part(fpart)
                        if item:
                            attachments.append(item)
                        notes.append(note)
                if notes:
                    text = (text + "\n" if text else "") + "\n".join(notes)
                blocks.append(format_tool_result(
                    text, res.get("toolName") or res.get("name"),
                    res.get("target") or ""))
        else:
            raise BridgeError(400, f"unsupported delta role {role!r}", "invalid_request")
    body = "\n\n".join(blocks)
    if not body and not attachments:
        raise BridgeError(400, "delta carries no text or attachments", "invalid_request")
    return body, attachments, first_user
