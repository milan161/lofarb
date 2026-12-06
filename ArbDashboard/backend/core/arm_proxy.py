import base64
import json
import subprocess
from urllib.parse import urlencode
from core.container import get_container


def arm_api_via_ssh(method: str, path: str, query: dict = None, json_body: dict = None, timeout: int = 60) -> dict:
    """通过 ssh arm 在 ARM 本地调其后端 HTTP API（localhost:8000），返回解析后的 dict。"""
    url = "http://127.0.0.1:8000" + path
    if query:
        url += "?" + urlencode(query)
    if method.upper() == "POST" and json_body is not None:
        body_b64 = base64.b64encode(json.dumps(json_body).encode("utf-8")).decode("ascii")
        remote = (
            'import json, base64, urllib.request\n'
            'body=base64.b64decode("' + body_b64 + '")\n'
            'req=urllib.request.Request("' + url + '", data=body, headers={"Content-Type":"application/json"}, method="POST")\n'
            'try:\n'
            '    r=urllib.request.urlopen(req, timeout=30); print(r.read().decode())\n'
            'except Exception as e:\n'
            '    print(json.dumps({"status":"error","message":str(e)[:300]}))\n'
        )
    else:
        remote = (
            'import json, urllib.request\n'
            'req=urllib.request.Request("' + url + '", method="GET")\n'
            'try:\n'
            '    r=urllib.request.urlopen(req, timeout=30); print(r.read().decode())\n'
            'except Exception as e:\n'
            '    print(json.dumps({"status":"error","message":str(e)[:300]}))\n'
        )
    try:
        cmd = 'ssh -o ConnectTimeout=15 -o StrictHostKeyChecking=no -o BatchMode=yes arm "python3 -"'
        proc = subprocess.run(
            cmd, shell=True, input=remote, capture_output=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        if proc.returncode != 0:
            return {"status": "error", "message": f"SSH/ARM 调用失败: {(proc.stderr or '').strip()[:300]}"}
        out = (proc.stdout or "").strip()
        if not out:
            return {"status": "error", "message": "ARM 返回空"}
        try:
            return json.loads(out.splitlines()[-1])
        except Exception:
            return {"status": "error", "message": f"ARM 返回非JSON: {out[:200]}"}
    except subprocess.TimeoutExpired:
        return {"status": "error", "message": "SSH 超时（arm 不可达）"}
    except Exception as e:
        return {"status": "error", "message": str(e)[:300]}


def is_arm() -> bool:
    root_db_path = get_container().root_db_path
    return "/home/ubuntu" in root_db_path or root_db_path.startswith("/home")
