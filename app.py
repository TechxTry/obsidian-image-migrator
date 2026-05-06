import json
import os
import queue
import re
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass, asdict
from pathlib import Path
from urllib.parse import unquote

import requests
from flask import Flask, Response, jsonify, render_template_string, request

# ── 核心迁移逻辑 ────────────────────────────────────────────────────────────

IMAGE_PATTERN = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
SKIP_PREFIXES = ("http://", "https://", "data:", "mailto:")


@dataclass
class Config:
    vault_path: str = ""
    upload_url: str = ""
    auth_header_name: str = "Authorization"
    auth_header_value: str = ""
    file_field_name: str = "image"
    request_timeout: int = 30
    delete_local_after_upload: bool = False


CONFIG_PATH = Path(__file__).with_name("config.json")


def load_config() -> Config:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            return Config(**{k: v for k, v in data.items() if k in Config.__dataclass_fields__})
        except Exception:
            pass
    return Config()


def save_config(cfg: Config):
    CONFIG_PATH.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8"
    )


class ObsidianImageMigrator:
    def __init__(self, cfg: Config, log_queue: queue.Queue):
        self.cfg = cfg
        self.q = log_queue
        self.upload_cache: dict = {}
        self.uploaded_local_paths: set = set()
        self.session = requests.Session()

    def log(self, msg: str):
        self.q.put(msg)

    def run(self):
        vault = Path(self.cfg.vault_path).expanduser().resolve()
        if not vault.exists() or not vault.is_dir():
            raise ValueError(f"Vault 路径不存在: {vault}")

        md_files = list(vault.rglob("*.md"))
        if not md_files:
            self.log("未找到任何 Markdown 文件，任务结束。")
            return

        total = len(md_files)
        self.log(f"扫描到 {total} 个 Markdown 文件，开始处理...")

        changed = replaced = failed = 0
        for idx, md_file in enumerate(md_files, 1):
            fc, fr, ff = self._process_md_file(md_file, vault)
            changed += fc
            replaced += fr
            failed += ff
            self.log(f"[进度] {idx}/{total} - {md_file.name}")

        if self.cfg.delete_local_after_upload:
            self._delete_uploaded_files()

        self.log("━━━━━━━━━━━━ 执行完成 ━━━━━━━━━━━━")
        self.log(f"更新文件数: {changed}")
        self.log(f"替换链接数: {replaced}")
        self.log(f"上传失败数: {failed}")

    def _process_md_file(self, md_path: Path, vault: Path):
        original = md_path.read_text(encoding="utf-8")
        replaced_count = failed_count = 0
        changed = False

        def replace_callback(match):
            nonlocal replaced_count, failed_count, changed
            alt = match.group(1)
            raw = match.group(2).strip()

            local = self._resolve_local(raw, md_path, vault)
            if local is None:
                return match.group(0)

            url = self.upload_cache.get(str(local))
            if url is None:
                try:
                    url = self._upload(local)
                    self.upload_cache[str(local)] = url
                    self.uploaded_local_paths.add(local)
                except Exception as exc:
                    failed_count += 1
                    self.log(f"[上传失败] {local.name} → {exc}")
                    return match.group(0)

            replaced_count += 1
            changed = True
            self.log(f"[替换] {md_path.name}: {local.name} → {url}")
            return f"![{alt}]({url})"

        updated = IMAGE_PATTERN.sub(replace_callback, original)
        if changed:
            md_path.write_text(updated, encoding="utf-8")
            self.log(f"[已更新] {md_path}")

        return int(changed), replaced_count, failed_count

    def _resolve_local(self, raw: str, md_path: Path, vault: Path):
        link = raw.strip()
        if not link or link.startswith(SKIP_PREFIXES):
            return None
        if link.startswith("<") and link.endswith(">"):
            link = link[1:-1].strip()
        # 去掉 markdown 链接标题部分（如 "image.png \"title\""）
        if " " in link:
            link = link.split(" ", 1)[0]

        decoded = unquote(link)

        # 1. 绝对路径
        if decoded.startswith("/"):
            candidate = (vault / decoded.lstrip("/")).resolve()
            if candidate.exists() and candidate.is_file():
                return candidate
            return None

        # 2. 相对路径（包含目录分隔符）→ 相对 md 文件所在目录
        if "/" in decoded or os.sep in decoded:
            candidate = (md_path.parent / decoded).resolve()
            if candidate.exists() and candidate.is_file():
                return candidate
            return None

        # 3. 纯文件名（Obsidian 特性：在整个 Vault 内搜索）
        filename = decoded
        # 优先：md 文件同级目录
        candidate = (md_path.parent / filename).resolve()
        if candidate.exists() and candidate.is_file():
            return candidate
        # 次选：Vault 根目录
        candidate = (vault / filename).resolve()
        if candidate.exists() and candidate.is_file():
            return candidate
        # 兜底：在整个 Vault 递归搜索（只取第一个匹配）
        matches = list(vault.rglob(filename))
        image_matches = [p for p in matches if p.is_file()]
        if image_matches:
            return image_matches[0]

        return None

    def _upload(self, image_path: Path) -> str:
        headers = {}
        if self.cfg.auth_header_name and self.cfg.auth_header_value:
            headers[self.cfg.auth_header_name] = self.cfg.auth_header_value

        with image_path.open("rb") as f:
            resp = self.session.post(
                self.cfg.upload_url,
                files={self.cfg.file_field_name: (image_path.name, f, "application/octet-stream")},
                headers=headers,
                timeout=self.cfg.request_timeout,
            )
        resp.raise_for_status()

        try:
            data = resp.json()
        except ValueError:
            text = resp.text.strip()
            if text.startswith(("http://", "https://")):
                return text
            raise ValueError(f"接口返回非 JSON 且无法解析 URL: {resp.text[:200]}")

        url = self._extract_url(data)
        if not url:
            raise ValueError(f"接口返回中未找到 URL: {str(data)[:200]}")
        return url

    def _extract_url(self, data) -> str:
        def scan(obj):
            if isinstance(obj, str) and obj.startswith(("http://", "https://")):
                return obj
            if isinstance(obj, list):
                for item in obj:
                    r = scan(item)
                    if r:
                        return r
            if isinstance(obj, dict):
                for key in ("url", "src", "link", "result", "data"):
                    r = scan(obj.get(key))
                    if r:
                        return r
            return None

        return scan(data) or ""

    def _delete_uploaded_files(self):
        for p in sorted(self.uploaded_local_paths):
            try:
                if p.exists():
                    p.unlink()
                    self.log(f"[已删除] {p}")
            except Exception as exc:
                self.log(f"[删除失败] {p} → {exc}")


# ── Flask Web 界面 ───────────────────────────────────────────────────────────

app = Flask(__name__)
log_queue: queue.Queue = queue.Queue()
migration_running = False

HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Obsidian 图片迁移工具</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: #f0f2f5; color: #222; min-height: 100vh; }
  .container { max-width: 820px; margin: 36px auto; padding: 0 16px 60px; }
  h1 { font-size: 22px; font-weight: 700; margin-bottom: 24px; color: #1a1a1a; }
  .card { background: #fff; border-radius: 12px; padding: 28px 32px;
          box-shadow: 0 2px 12px rgba(0,0,0,.08); margin-bottom: 20px; }
  .card h2 { font-size: 15px; font-weight: 600; color: #555;
             text-transform: uppercase; letter-spacing: .05em; margin-bottom: 20px; }
  .field { display: flex; align-items: center; margin-bottom: 16px; gap: 12px; }
  .field label { width: 160px; flex-shrink: 0; font-size: 14px; color: #444; }
  .field input[type=text], .field input[type=password], .field input[type=number] {
    flex: 1; padding: 8px 12px; border: 1px solid #d0d0d0; border-radius: 8px;
    font-size: 14px; outline: none; transition: border .2s; }
  .field input:focus { border-color: #4f80ff; box-shadow: 0 0 0 3px rgba(79,128,255,.12); }
  .field.checkbox { gap: 10px; }
  .field.checkbox input { width: 18px; height: 18px; cursor: pointer; }
  .field.checkbox label { width: auto; }
  .actions { display: flex; gap: 12px; flex-wrap: wrap; }
  button { padding: 10px 24px; border: none; border-radius: 8px;
           font-size: 14px; font-weight: 600; cursor: pointer; transition: opacity .15s; }
  button:hover { opacity: .85; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  .btn-primary { background: #4f80ff; color: #fff; }
  .btn-secondary { background: #e8eaed; color: #333; }
  .btn-danger { background: #ff4d4f; color: #fff; }
  #log-box { background: #1e1e1e; color: #d4d4d4; border-radius: 10px; padding: 16px 18px;
             font-family: "SF Mono", Menlo, monospace; font-size: 13px; line-height: 1.7;
             height: 340px; overflow-y: auto; white-space: pre-wrap; word-break: break-all; }
  .progress-wrap { margin: 14px 0 0; }
  #progress-bar { width: 0%; height: 8px; background: #4f80ff; border-radius: 4px;
                  transition: width .3s; }
  .progress-bg { background: #e8eaed; border-radius: 4px; overflow: hidden; }
  #status-text { font-size: 13px; color: #888; margin-top: 6px; }
  .tag { display:inline-block; padding:2px 8px; border-radius:20px;
         font-size:12px; font-weight:600; margin-right:4px; }
  .tag-warn { background:#fff3cd; color:#856404; }
</style>
</head>
<body>
<div class="container">
  <h1>Obsidian 本地图片迁移工具</h1>

  <div class="card">
    <h2>配置</h2>
    <form id="cfg-form">
      <div class="field">
        <label>Vault 路径</label>
        <input type="text" name="vault_path" id="vault_path" value="{{ cfg.vault_path }}" placeholder="/Users/你的用户名/Documents/Obsidian" required>
        <button type="button" class="btn-secondary" style="padding:8px 14px;white-space:nowrap;flex-shrink:0" onclick="pickFolder()">选择目录</button>
      </div>
      <div class="field">
        <label>上传接口 URL</label>
        <input type="text" name="upload_url" value="{{ cfg.upload_url }}" placeholder="http://127.0.0.1:36677/upload" required>
      </div>
      <div class="field">
        <label>鉴权 Header 名称</label>
        <input type="text" name="auth_header_name" value="{{ cfg.auth_header_name }}" placeholder="Authorization（无需鉴权则留空）">
      </div>
      <div class="field">
        <label>鉴权 Header 值</label>
        <input type="password" name="auth_header_value" value="{{ cfg.auth_header_value }}" placeholder="留空表示无鉴权">
      </div>
      <div class="field">
        <label>上传文件字段名</label>
        <input type="text" name="file_field_name" value="{{ cfg.file_field_name }}" placeholder="image">
      </div>
      <div class="field">
        <label>请求超时（秒）</label>
        <input type="number" name="request_timeout" value="{{ cfg.request_timeout }}" min="1" max="300">
      </div>
      <div class="field checkbox">
        <input type="checkbox" name="delete_local_after_upload" id="del-chk" {% if cfg.delete_local_after_upload %}checked{% endif %}>
        <label for="del-chk">
          上传成功后删除本地图片
          <span class="tag tag-warn">谨慎</span>
        </label>
      </div>
      <div class="actions" style="margin-top:8px">
        <button type="submit" class="btn-secondary">保存配置</button>
        <button type="button" class="btn-primary" id="start-btn" onclick="startMigration()">开始迁移</button>
      </div>
    </form>
  </div>

  <div class="card">
    <h2>执行日志</h2>
    <div class="progress-wrap">
      <div class="progress-bg"><div id="progress-bar"></div></div>
      <div id="status-text">等待开始...</div>
    </div>
    <div id="log-box" style="margin-top:14px"></div>
  </div>
</div>

<script>
let evtSource = null;

async function pickFolder() {
  const res = await fetch('/pick-folder');
  const j = await res.json();
  if (j.ok && j.path) {
    document.getElementById('vault_path').value = j.path;
  } else if (j.error) {
    alert('选择目录失败: ' + j.error);
  }
}

document.getElementById('cfg-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const data = Object.fromEntries(fd.entries());
  data.request_timeout = parseInt(data.request_timeout) || 30;
  data.delete_local_after_upload = fd.has('delete_local_after_upload');
  const res = await fetch('/save-config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(data)
  });
  const j = await res.json();
  alert(j.ok ? '配置已保存' : '保存失败: ' + j.error);
});

async function startMigration() {
  const fd = new FormData(document.getElementById('cfg-form'));
  const data = Object.fromEntries(fd.entries());
  data.request_timeout = parseInt(data.request_timeout) || 30;
  data.delete_local_after_upload = fd.has('delete_local_after_upload');

  const saveRes = await fetch('/save-config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(data)
  });
  if (!(await saveRes.json()).ok) { alert('保存配置失败'); return; }

  document.getElementById('start-btn').disabled = true;
  document.getElementById('log-box').textContent = '';
  document.getElementById('progress-bar').style.width = '0%';
  document.getElementById('status-text').textContent = '启动中...';

  const startRes = await fetch('/start', {method:'POST'});
  const j = await startRes.json();
  if (!j.ok) {
    alert(j.error);
    document.getElementById('start-btn').disabled = false;
    return;
  }

  if (evtSource) evtSource.close();
  evtSource = new EventSource('/stream');
  let count = 0;
  evtSource.onmessage = (e) => {
    const box = document.getElementById('log-box');
    if (e.data === '__DONE__') {
      evtSource.close();
      document.getElementById('start-btn').disabled = false;
      document.getElementById('progress-bar').style.width = '100%';
      document.getElementById('status-text').textContent = '迁移完成';
      return;
    }
    if (e.data.startsWith('[进度]')) {
      const m = e.data.match(/(\\d+)\\/(\\d+)/);
      if (m) {
        const pct = Math.round(parseInt(m[1]) / parseInt(m[2]) * 100);
        document.getElementById('progress-bar').style.width = pct + '%';
        document.getElementById('status-text').textContent = `处理中 ${m[1]} / ${m[2]}`;
      }
    }
    box.textContent += e.data + '\\n';
    box.scrollTop = box.scrollHeight;
  };
  evtSource.onerror = () => {
    evtSource.close();
    document.getElementById('start-btn').disabled = false;
    document.getElementById('status-text').textContent = '连接中断';
  };
}
</script>
</body>
</html>"""


@app.route("/pick-folder")
def pick_folder():
    import subprocess
    import platform
    system = platform.system()
    try:
        if system == "Darwin":
            script = (
                'tell app "Finder" to POSIX path of '
                '(choose folder with prompt "选择 Obsidian Vault 目录")'
            )
            r = subprocess.run(["osascript", "-e", script],
                               capture_output=True, text=True, timeout=120)
            path = r.stdout.strip().rstrip("/") if r.returncode == 0 else ""

        elif system == "Windows":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
                "$d.Description = '选择 Obsidian Vault 目录';"
                "$d.ShowNewFolderButton = $false;"
                "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }"
            )
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=120
            )
            path = r.stdout.strip() if r.returncode == 0 else ""

        else:
            # Linux: 优先 zenity，备选 kdialog
            for cmd in (
                ["zenity", "--file-selection", "--directory", "--title=选择 Obsidian Vault 目录"],
                ["kdialog", "--getexistingdirectory", "/"],
            ):
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                    if r.returncode == 0:
                        path = r.stdout.strip()
                        break
                except FileNotFoundError:
                    continue
            else:
                path = ""

        return jsonify({"ok": True, "path": path})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)})


@app.route("/")
def index():
    cfg = load_config()
    return render_template_string(HTML, cfg=cfg)


@app.route("/save-config", methods=["POST"])
def save_config_route():
    try:
        data = request.get_json(force=True)
        cfg = Config(
            vault_path=data.get("vault_path", ""),
            upload_url=data.get("upload_url", ""),
            auth_header_name=data.get("auth_header_name", "Authorization"),
            auth_header_value=data.get("auth_header_value", ""),
            file_field_name=data.get("file_field_name", "image") or "image",
            request_timeout=int(data.get("request_timeout", 30)),
            delete_local_after_upload=bool(data.get("delete_local_after_upload", False)),
        )
        save_config(cfg)
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)})


@app.route("/start", methods=["POST"])
def start_route():
    global migration_running, log_queue
    if migration_running:
        return jsonify({"ok": False, "error": "迁移任务正在运行中"})

    cfg = load_config()
    if not cfg.vault_path or not cfg.upload_url:
        return jsonify({"ok": False, "error": "请先填写 Vault 路径和上传接口 URL"})

    log_queue = queue.Queue()
    migration_running = True

    def worker():
        global migration_running
        try:
            ObsidianImageMigrator(cfg, log_queue).run()
        except Exception as exc:
            log_queue.put(f"[错误] {exc}")
        finally:
            log_queue.put("__DONE__")
            migration_running = False

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/stream")
def stream():
    def generate():
        while True:
            try:
                msg = log_queue.get(timeout=30)
                yield f"data: {msg}\n\n"
                if msg == "__DONE__":
                    break
            except queue.Empty:
                yield "data: \n\n"

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def main():
    port = 18765
    url = f"http://127.0.0.1:{port}"
    print(f"启动中，浏览器将自动打开: {url}")
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
