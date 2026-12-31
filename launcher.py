import json
import urllib.request
import hashlib
import os
import re
import socket
import requests
import shutil
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
import subprocess
import threading
import time
from pathlib import Path

import minecraft_launcher_lib as mll
import webview

ROOT = Path.home() / ".schoolvisuals"
SETTINGS = ROOT / "settings.json"
LOG = ROOT / "game.log"
REDIRECT = "http://localhost:53682"
# Вставь сюда Application (client) ID из Azure
CLIENT_ID = ""


def load():
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(**new):
    ROOT.mkdir(exist_ok=True)
    SETTINGS.write_text(json.dumps({**load(), **new}), encoding="utf-8")


def microsoft_login(client_id):
    auth = mll.microsoft_account
    token = load().get("refresh")
    if token:
        try:
            return auth.complete_refresh(client_id, None, None, token)
        except mll.exceptions.InvalidRefreshToken:
            pass
    url, state, verifier = auth.get_secure_login_data(client_id, REDIRECT)
    result = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if "code=" in self.path:
                result["url"] = REDIRECT + self.path
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("Готово, вернись в лаунчер.".encode())

        def log_message(self, *args):
            pass  # в .exe без консоли обычный вывод роняет обработчик

    with HTTPServer(("localhost", 53682), Handler) as server:
        server.timeout = 180
        webbrowser.open(url)
        server.handle_request()
    if "url" not in result:
        raise RuntimeError("вход не завершён")
    code = auth.parse_auth_code_url(result["url"], state)
    return auth.complete_login(client_id, None, REDIRECT, code, verifier)


def modrinth(path, **params):
    response = requests.get("https://api.modrinth.com/v2/" + path, params=params, timeout=20,
                            headers={"User-Agent": "SchoolVisuals/1.0"})
    response.raise_for_status()
    return response.json()


def varint(number):
    number &= 0xFFFFFFFF
    out = b""
    while True:
        byte, number = number & 0x7F, number >> 7
        out += bytes([byte | (0x80 if number else 0)])
        if not number:
            return out


def read_varint(stream):
    number = 0
    for shift in range(0, 35, 7):
        byte = stream.read(1)
        if not byte:
            break
        number |= (byte[0] & 0x7F) << shift
        if not byte[0] & 0x80:
            return number
    raise ValueError("нет ответа")


def valid_address(address):
    return bool(re.fullmatch(r"[A-Za-z0-9.-]{1,100}(:[0-9]{1,5})?", address))


class Api:
    busy = False
    _window = None
    _last = 0
    _max = 1
    _percent = -1

    def settings(self):
        return load()

    def status(self, text):
        # при скачивании тысячи сообщений, без паузы окно зависает
        if text.startswith("Download") and time.time() - self._last < 0.3:
            return
        self._last = time.time()
        self._window.evaluate_js(f"setStatus({json.dumps(text)})")

    def _dir(self, version, kind):
        if kind not in ("mods", "resourcepacks"):
            raise ValueError(kind)
        path = ROOT / "instances" / version.replace(" ", "-") / kind
        path.mkdir(parents=True, exist_ok=True)
        return path

    def files(self, version, kind):
        ext = ".jar" if kind == "mods" else ".zip"
        found = [{"name": f.name, "on": f.suffix == ext}
                 for f in self._dir(version, kind).iterdir()
                 if f.name.endswith((ext, ext + ".disabled"))]
        return sorted(found, key=lambda f: f["name"].lower())

    def toggle(self, version, kind, name):
        path = self._dir(version, kind) / Path(name).name
        if path.suffix == ".disabled":
            path.replace(path.with_suffix(""))
        else:
            path.replace(path.with_name(path.name + ".disabled"))

    def add(self, version, kind):
        types = ("Моды (*.jar)",) if kind == "mods" else ("Ресурспаки (*.zip)",)
        picked = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True, file_types=types)
        for source in picked or []:
            shutil.copy2(source, self._dir(version, kind) / Path(source).name)

    def _installed(self, version):
        folder = self._dir(version, "mods")
        try:
            data = json.loads((folder / "modrinth.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {key: name for key, name in data.items()
                if (folder / name).exists() or (folder / (name + ".disabled")).exists()}

    def search(self, version, query, offset, category=""):
        number = version.split(" ")[0]
        facets = [["project_type:mod"], ["categories:fabric"], ["versions:" + number]]
        if category:
            facets.append(["categories:" + category])
        found = modrinth("search", query=query, facets=json.dumps(facets), limit=20, offset=offset,
                         index="relevance" if query else "downloads")
        installed = self._installed(version)
        return [{"id": h["project_id"], "title": h["title"], "text": h["description"],
                 "icon": h.get("icon_url") or "", "downloads": h["downloads"], "likes": h.get("follows", 0),
                 "installed": h["project_id"] in installed} for h in found["hits"]]

    def install_mod(self, version, project_id):
        """Скачивает мод и обязательные зависимости. Возвращает текст ошибки или пустую строку."""
        try:
            folder = self._dir(version, "mods")
            installed = self._installed(version)
            queue, seen = [project_id], set()
            while queue:
                project = queue.pop()
                if project in seen or project in installed:
                    continue
                seen.add(project)
                builds = modrinth(f"project/{project}/version", loaders='["fabric"]',
                                  game_versions=json.dumps([version.split(" ")[0]]))
                if not builds:
                    return "Для этой версии нет сборки мода или его зависимости"
                files = builds[0]["files"]
                file = next((f for f in files if f["primary"]), files[0])
                content = requests.get(file["url"], timeout=120).content
                if hashlib.sha1(content).hexdigest() != file["hashes"]["sha1"]:
                    return "Файл скачался с ошибкой, попробуй ещё раз"
                name = Path(file["filename"]).name
                (folder / name).write_bytes(content)
                installed[project] = name
                (folder / "modrinth.json").write_text(json.dumps(installed), encoding="utf-8")
                queue += [d["project_id"] for d in builds[0]["dependencies"]
                          if d["dependency_type"] == "required" and d.get("project_id")]
            return ""
             def update_schoolvisuals(self, version):
        try:
            api_url = (
                "https://api.github.com/repos/"
                "yorewelcome7-blip/fdgdfg/releases/latest"
            )

            request = urllib.request.Request(
                api_url,
                headers={"User-Agent": "SchoolVisuals-Launcher"}
            )

            with urllib.request.urlopen(request, timeout=20) as response:
                release = json.loads(response.read().decode("utf-8"))

            assets = release.get("assets", [])

            jars = [
                asset for asset in assets
                if asset["name"].lower().endswith(".jar")
                and "sources" not in asset["name"].lower()
                and "javadoc" not in asset["name"].lower()
            ]

            if not jars:
                print("SchoolVisuals: JAR не найден в последнем релизе.")
                return

            # Если JAR несколько, выбираем файл с названием SchoolVisuals.
            school_jars = [
                asset for asset in jars
                if "schoolvisuals" in asset["name"].lower()
            ]

            if len(school_jars) == 1:
                asset = school_jars[0]
            elif len(jars) == 1:
                asset = jars[0]
            else:
                print("SchoolVisuals: найдено несколько JAR, нужна проверка.")
                return

            mods_dir = ROOT / "instances" / version.replace(" ", "-") / "mods"
            mods_dir.mkdir(parents=True, exist_ok=True)

            download_request = urllib.request.Request(
                asset["browser_download_url"],
                headers={"User-Agent": "SchoolVisuals-Launcher"}
            )

            with urllib.request.urlopen(download_request, timeout=60) as response:
                jar_data = response.read()

            new_jar = mods_dir / asset["name"]
            temp_jar = mods_dir / (asset["name"] + ".tmp")
            temp_jar.write_bytes(jar_data)

            # Удаляем предыдущие версии только SchoolVisuals.
            for old_jar in mods_dir.glob("*.jar"):
                if "schoolvisuals" in old_jar.name.lower():
                    old_jar.unlink()

            temp_jar.replace(new_jar)

            print(f"SchoolVisuals обновлён: {asset['name']}")

        except Exception as error:
            print(f"Не удалось обновить SchoolVisuals: {error}")
        except Exception as error:
            return f"Ошибка: {error}"

    def builds(self, versions):
        stats = load().get("stats", {})
        return [{"version": v, "mods": sum(f["on"] for f in self.files(v, "mods")),
                 **stats.get(v, {"last": 0, "seconds": 0})} for v in versions]

    def open_mods(self, version):
        os.startfile(self._dir(version, "mods"))

    def open_root(self):
        path = ROOT / "instances"
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def servers(self):
        return load().get("servers", ["play.funtime.su"])

    def add_server(self, address):
        address = address.strip()
        if valid_address(address) and address not in self.servers():
            save(servers=(self.servers() + [address])[-4:])

    def remove_server(self, address):
        save(servers=[a for a in self.servers() if a != address])

    def ping(self, address):
        """Число игроков на сервере или None, если он не ответил."""
        try:
            host, _, port = address.partition(":")
            port = int(port or 25565)
            name = host.encode("idna")
            hello = b"\x00" + varint(-1) + varint(len(name)) + name + port.to_bytes(2, "big") + b"\x01"
            with socket.create_connection((host, port), timeout=4) as link:
                link.sendall(varint(len(hello)) + hello + b"\x01\x00")
                stream = link.makefile("rb")
                read_varint(stream)
                read_varint(stream)
                reply = json.loads(stream.read(read_varint(stream)))
            return reply["players"]["online"]
        except Exception:
            return None

    def minimize(self):
        self._window.minimize()

    def close(self):
        self._window.destroy()

    def has_id(self):
        return bool(CLIENT_ID or load().get("client_id"))

    def _accounts(self):
        data = load()
        accounts = data.get("accounts", [])
        if not accounts and data.get("name"):
            mode = data.get("account_mode", "microsoft")
            account = {"id": data.get("offline_uuid") if mode == "offline" else "microsoft:" + data["name"].lower(),
                       "name": data["name"], "mode": mode}
            if mode == "offline": account["uuid"] = data.get("offline_uuid", "")
            elif data.get("refresh"): account["refresh"] = data["refresh"]
            accounts = [account]
            save(accounts=accounts, active_account=account["id"])
        return accounts

    def account_list(self):
        active = load().get("active_account", "")
        return [{"id": a["id"], "name": a["name"], "mode": a["mode"], "active": a["id"] == active}
                for a in self._accounts()]

    def _active_account(self):
        accounts = self._accounts(); active = load().get("active_account", "")
        return next((a for a in accounts if a["id"] == active), accounts[0] if accounts else {})

    def account_name(self):
        return self._active_account().get("name", "")

    def account_mode(self):
        return self._active_account().get("mode", "microsoft")

    def select_account(self, account_id):
        account = next((a for a in self._accounts() if a["id"] == account_id), None)
        if not account: raise ValueError("Аккаунт не найден")
        save(active_account=account_id, name=account["name"], account_mode=account["mode"],
             refresh=account.get("refresh"), offline_uuid=account.get("uuid", ""))
        self._window.evaluate_js("showAccount()")
        self.status("Выбран аккаунт: " + account["name"])

    def remove_account(self, account_id):
        accounts = [a for a in self._accounts() if a["id"] != account_id]
        active = load().get("active_account", "")
        if active == account_id: active = accounts[0]["id"] if accounts else ""
        selected = next((a for a in accounts if a["id"] == active), {})
        save(accounts=accounts, active_account=active, name=selected.get("name", ""),
             account_mode=selected.get("mode", "microsoft"), refresh=selected.get("refresh"),
             offline_uuid=selected.get("uuid", ""))
        self._window.evaluate_js("showAccount()")

    def set_offline(self, name):
        name = name.strip()[:16]
        if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", name):
            raise ValueError("Ник должен содержать 3–16 символов: латиница, цифры или _")
        raw = hashlib.md5(("OfflinePlayer:" + name).encode("utf-8")).digest()
        player_id = str(uuid.UUID(bytes=raw, version=3))
        accounts = self._accounts()
        account = {"id": "offline:" + name.lower(), "name": name, "mode": "offline", "uuid": player_id}
        accounts = [a for a in accounts if a["id"] != account["id"]] + [account]
        save(accounts=accounts, active_account=account["id"], account_mode="offline", name=name,
             offline_uuid=player_id, refresh=None)
        self._window.evaluate_js("showAccount()")
        self.status("Оффлайн-аккаунт выбран: " + name)
        return name

    def login(self):
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=self._login, daemon=True).start()

    def _login(self):
        try:
            self.status("Вход в аккаунт Microsoft...")
            account = microsoft_login(CLIENT_ID or load().get("client_id"))
            if "access_token" not in account:
                raise RuntimeError("войти не удалось")
            accounts = self._accounts()
            profile = {"id": "microsoft:" + account["name"].lower(), "name": account["name"],
                       "mode": "microsoft", "refresh": account["refresh_token"]}
            accounts = [a for a in accounts if a["id"] != profile["id"]] + [profile]
            save(accounts=accounts, active_account=profile["id"], refresh=profile["refresh"],
                 name=profile["name"], account_mode="microsoft")
            self._window.evaluate_js("showAccount()")
            self.status("Вход выполнен")
        except mll.exceptions.AccountNotOwnMinecraft:
            self.status("На этом аккаунте не куплен Minecraft")
        except mll.exceptions.AzureAppNotPermitted:
            self.status("Mojang ещё не одобрил этот ID")
        except Exception as error:
            self.status(f"Ошибка: {error}")
        finally:
            self.busy = False

    def set_id(self, client_id):
        save(client_id=client_id.strip(), refresh=None)

    def progress(self, value):
        percent = min(100, value * 100 // max(self._max, 1))
        if percent != self._percent:
            self._percent = percent
            self._window.evaluate_js(f"setProgress({percent})")

    def set_color(self, color):
        save(color=color)

    def logout(self):
        save(refresh=None, name="", account_mode="microsoft")
        self._window.evaluate_js("showAccount()")
        self.status("Вышел из аккаунта")

    def play(self, version, server=""):
        if self.busy:
            return
        self.busy = True
        save(version=version)
        threading.Thread(target=self.run, args=(version, server), daemon=True).start()

    def run(self, version, server=""):
        try:
            data = load()
            selected = self._active_account()
            if selected and selected.get("mode") == "offline":
                player_name = selected["name"]
                player_uuid = selected.get("uuid") or str(uuid.UUID(bytes=hashlib.md5(("OfflinePlayer:" + player_name).encode()).digest(), version=3))
                account = {"name": player_name, "id": player_uuid, "access_token": ""}
                self.status("Запуск в оффлайн-режиме...")
            else:
                client_id = CLIENT_ID or data.get("client_id")
                if not client_id: raise RuntimeError("нужен Application ID для входа в Microsoft")
                self.status("Вход в аккаунт Microsoft...")
                if selected and selected.get("refresh"): save(refresh=selected["refresh"])
                account = microsoft_login(client_id)
                if "access_token" not in account: raise RuntimeError("войти не удалось")
                accounts = self._accounts()
                profile = {"id": "microsoft:" + account["name"].lower(), "name": account["name"],
                           "mode": "microsoft", "refresh": account["refresh_token"]}
                accounts = [a for a in accounts if a["id"] != profile["id"]] + [profile]
                save(accounts=accounts, active_account=profile["id"], refresh=profile["refresh"],
                     name=profile["name"], account_mode="microsoft")
                self._window.evaluate_js("showAccount()")

            number, loader = version.split(" ")
            callback = {"setStatus": self.status, "setProgress": self.progress,
                        "setMax": lambda value: setattr(self, "_max", value)}
            self.status("Скачиваю Minecraft...")
            mll.install.install_minecraft_version(number, ROOT, callback=callback)
            launch_id = number
            runtime = mll.runtime.get_version_runtime_information(number, ROOT)
            java = mll.runtime.get_executable_path(runtime["name"], ROOT)
            if loader == "Fabric":
                launch_id = mll.mod_loader.get_mod_loader("fabric").install(number, ROOT, callback=callback, java=java)

            game_dir = ROOT / "instances" / version.replace(" ", "-")
            if loader == "Fabric":
    self.update_schoolvisuals(version)
            game_dir.mkdir(parents=True, exist_ok=True)
            options = {
                "username": account["name"],
                "uuid": account["id"],
                "token": account["access_token"],
                "gameDirectory": str(game_dir),
                "jvmArguments": ["-Xmx4G"],
                "launcherName": "School Visuals",
            }
            if server and valid_address(server):
                options["quickPlayMultiplayer"] = server
            command = mll.command.get_minecraft_command(launch_id, ROOT, options)
            self.status("Игра запущена")
            started = time.time()
            with open(LOG, "w", encoding="utf-8") as out:
                code = subprocess.run(command, cwd=game_dir, stdin=subprocess.DEVNULL, stdout=out,
                                      stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW).returncode
            stats = load().get("stats", {})
            old = stats.get(version, {}).get("seconds", 0)
            stats[version] = {"last": time.time(), "seconds": old + time.time() - started}
            save(stats=stats)
            self.status("Игра закрыта" if code == 0 else "Игра вылетела, подробности в .schoolvisuals/game.log")
        except mll.exceptions.AccountNotOwnMinecraft:
            self.status("На этом аккаунте не куплен Minecraft")
        except mll.exceptions.AzureAppNotPermitted:
            self.status("Mojang ещё не одобрил этот ID")
        except Exception as error:
            LOG.write_text(traceback.format_exc(), encoding="utf-8")
            self.status(f"Ошибка: {error}")
        finally:
            self.busy = False
            self._window.evaluate_js("setProgress(0)")


HTML = """
<!doctype html>
<meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Unbounded:wght@500;700&family=Manrope:wght@400;600;800&display=swap" rel="stylesheet">
<style>
:root { --accent: #d4af62; --light: color-mix(in srgb, var(--accent), white 50%);
  --dark: color-mix(in srgb, var(--accent), black 30%); }
/* Аккуратная прокрутка без белой системной полосы */
#logout { margin-top: 0 !important; }
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: Manrope, "Segoe UI", sans-serif; color: #f2ecdf; background: #0b0a0d; height: 100vh;
  display: flex; flex-direction: column; overflow: hidden; user-select: none; }
button { font: inherit; color: inherit; background: none; border: 0; cursor: pointer; border-radius: 12px; }
button:focus-visible { outline: 2px solid var(--accent); }
header { display: flex; align-items: center; height: 52px; padding: 0 10px 0 22px; }
.pywebview-drag-region { flex: 1; font: 700 17px Unbounded, sans-serif; color: var(--accent); line-height: 52px; }
header button { width: 36px; height: 32px; color: #9b948a; }
header button:hover { background: #ffffff14; color: #fff; }
.wrap { flex: 1; min-height: 0; display: grid; grid-template-columns: 64px 1fr 230px; gap: 12px; padding: 0 12px 12px; }
aside, main, section { background: #141217; border-radius: 20px; }
aside { display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 12px 0; }
aside button { width: 42px; height: 42px; font-size: 22px; color: #9b948a; }
aside button:hover { background: color-mix(in srgb, var(--accent) 15%, transparent); color: var(--accent); }
#logout { margin-top: auto; }
main { display: flex; flex-direction: column; align-items: center; justify-content: flex-end; padding: 24px; gap: 14px;
  background: radial-gradient(circle at 50% 40%, color-mix(in srgb, var(--accent) 33%, transparent), transparent 60%),
              repeating-conic-gradient(from 0deg at 50% 40%, color-mix(in srgb, var(--accent) 7%, transparent) 0 6deg, transparent 6deg 14deg), #141217; }
.cube { margin: auto; width: 130px; height: 130px; border-radius: 22px; transform: rotate(45deg);
  background: linear-gradient(135deg, var(--light), var(--dark) 55%, var(--dark)); box-shadow: 0 0 70px color-mix(in srgb, var(--accent) 53%, transparent); }
#play { padding: 18px 56px; font: 700 21px Unbounded, sans-serif; color: #1a1307; border-radius: 16px;
  background: linear-gradient(120deg, var(--dark), var(--light) 50%, var(--dark)); box-shadow: 0 10px 34px color-mix(in srgb, var(--accent) 33%, transparent); }
#play:hover { filter: brightness(1.1); }
#status { color: #9b948a; font-size: 15px; text-align: center; min-height: 18px; }
section { padding: 16px 12px; overflow: auto; }
h2 { font: 600 14px Manrope, "Segoe UI", sans-serif; letter-spacing: .045em; color: #e8e0e8; margin: 0 4px 12px; }
#list button { display: flex; justify-content: space-between; width: 100%; padding: 13px 14px; margin-bottom: 8px; background: #1d1a21; font-weight: 800; }
#list button:hover { background: #2a252e; }
#list button.on { background: color-mix(in srgb, var(--accent) 20%, transparent); box-shadow: inset 0 0 0 1px var(--accent); }
#list small { color: #9b948a; font-weight: 400; }
#accounts { margin-bottom: 20px; }
#colorHex { width:100%; padding:10px 11px; margin:0 0 8px; color:#eee8ef; background:#1b181f; border:1px solid #38313d; border-radius:10px; font:500 13px Manrope,"Segoe UI",sans-serif; outline:none; transition:border-color .18s,background .18s; }
#accountSelect:focus, #offlineName:focus, #colorHex:focus { border-color:color-mix(in srgb,var(--accent) 65%,#514853); background:#211d25; }
#appearance { margin:17px 0 0; padding:12px; border:1px solid #302a34; border-radius:13px; background:linear-gradient(145deg,#1c1920,#17141a); }
.appearance-head { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:10px; }
.appearance-head span { color:#bdb4c0; font:600 12px Manrope,sans-serif; }
#colorPreview { width:22px; height:22px; flex:none; border-radius:8px; background:var(--accent); border:2px solid #ffffff30; box-shadow:0 0 15px color-mix(in srgb,var(--accent) 35%,transparent); }
#hue { appearance:none; width:100%; height:7px; border:0; border-radius:10px; margin:4px 0 12px; background:linear-gradient(90deg,#f44,#ff0,#4f6,#4df,#46f,#d4f,#f44); cursor:pointer; }
#hue::-webkit-slider-thumb { appearance:none; width:15px; height:15px; border-radius:50%; background:#f4edf4; border:3px solid #29232d; box-shadow:0 1px 5px #0009; }
#hue::-moz-range-thumb { width:10px; height:10px; border-radius:50%; background:#f4edf4; border:3px solid #29232d; }
.color-swatches { display:grid; grid-template-columns:repeat(6,1fr); gap:7px; }
.color-swatch { width:100%; aspect-ratio:1; border-radius:8px; border:1px solid #ffffff25; transition:transform .15s,box-shadow .15s; }
.color-swatch:hover { transform:scale(1.09); }
.color-swatch.active { box-shadow:0 0 0 2px #17141a,0 0 0 3px var(--accent); }
#colorHex { margin:11px 0 0; padding:8px 10px; font-size:12px; letter-spacing:.06em; }
main { position: relative; overflow: hidden; isolation: isolate; }
main::before { content: ""; position: absolute; width: 900px; height: 900px; left: calc(50% - 450px); top: calc(40% - 450px);
  z-index: -1; background: repeating-conic-gradient(color-mix(in srgb, var(--accent) 8%, transparent) 0 6deg, transparent 6deg 15deg);
  border-radius: 50%; animation: spin 60s linear infinite; }
.cube { animation: float 4s ease-in-out infinite; }
.spark { position: absolute; bottom: -8px; width: 5px; height: 5px; border-radius: 50%; background: var(--light);
  z-index: -1; animation: rise linear infinite; }
#bar { width: 70%; height: 6px; border-radius: 3px; background: #ffffff12; overflow: hidden; }
#fill { height: 100%; width: 0; background: var(--accent); transition: width .3s; }
#tip { font-size: 14px; color: var(--accent); min-height: 16px; }
@keyframes spin { to { transform: rotate(360deg); } }
@keyframes float { 50% { transform: translateY(-16px) rotate(45deg) scale(1.06); box-shadow: 0 0 110px color-mix(in srgb, var(--accent) 80%, transparent); } }
@keyframes rise { to { transform: translateY(-520px); opacity: 0; } }
section { padding: 12px; }
section h2 { margin: 0 2px 8px; }
#account, #appId { width: 100%; padding: 9px; margin-bottom: 12px; border-radius: 10px; font-size: 14px; }
#account { background: #1d1a21; box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--accent) 50%, transparent); }
#account:hover { background: #2a252e; }
#appId { color: #eee8ef; background: #1b181f; border: 1px solid var(--accent); }
#appId[hidden] { display: none; }
#list { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-bottom: 12px; }
#list button { justify-content: center; width: auto; margin: 0; padding: 8px 0; font-size: 14px; }
#library { grid-column: 2 / -1; min-height: 0; display: grid; grid-template-columns: 220px 1fr 1fr; gap: 12px; }
#library section { min-height: 0; overflow: auto; padding: 16px 12px; }
#library[hidden], main[hidden], #side[hidden] { display: none; }
#library #list { grid-template-columns: 1fr 1fr; }
aside button.tab.on { background: color-mix(in srgb, var(--accent) 18%, transparent); color: var(--accent); }
#library .add { width: 100%; padding: 10px; margin-bottom: 10px; background: #1d1a21; color: var(--accent); }
.file { display: block; width: 100%; padding: 10px 12px; margin-bottom: 6px; text-align: left; font-size: 14px;
  background: #1d1a21; color: #77717c; overflow-wrap: anywhere; }
.file.on { background: color-mix(in srgb, var(--accent) 18%, #1d1a21); color: #f2ecdf; }
/* без обводок */
#account, #appId, #appearance, #colorHex, .color-swatch, #colorPreview, #list button.on { border: 0; box-shadow: none; }
#list button.on { background: var(--accent); color: #1a1307; }
.color-swatch.active { transform: scale(1.18); box-shadow: none; }
body, button, input, p { font-family: Manrope, "Segoe UI", sans-serif; }
#play, h2, #infoName, .pywebview-drag-region { font-family: Unbounded, sans-serif; }
.wrap { grid-template-columns: 64px 1fr 260px; }
#library { grid-template-columns: 250px 1fr 1fr; }
.playRow { display: flex; gap: 10px; }
#switch { width: 62px; font-size: 24px; background: #1d1a21; color: var(--accent); border-radius: 16px; }
#switch:hover { background: #2a252e; }
.empty { padding: 26px 0; text-align: center; font-size: 15px; color: #77717c; }
#info { padding: 14px; border-radius: 14px; background: #1d1a21; font-size: 14px; color: #b7b0a4; }
#infoName { display: block; margin-bottom: 8px; font-size: 17px; color: var(--accent); }
#info p { margin-bottom: 4px; }
#toPlay { width: 100%; margin-top: 10px; padding: 10px; background: var(--accent); color: #1a1307; font-weight: 800; }
#store { grid-column: 2 / -1; min-height: 0; display: grid; grid-template-columns: 1fr 220px; gap: 12px; }
#store[hidden], #more[hidden] { display: none; }
#store section { min-height: 0; overflow: auto; padding: 14px; }
#query { width: 100%; padding: 12px 14px; border: 0; outline: none; border-radius: 12px; background: #1d1a21; color: #f2ecdf; font-size: 15px; }
#storeNote { margin: 10px 2px; font-size: 13px; color: #9b948a; }
.mod { display: flex; align-items: center; gap: 14px; padding: 12px; margin-bottom: 8px; border-radius: 14px; background: #1a171e; }
.mod img { width: 52px; height: 52px; border-radius: 12px; background: #26222b; flex: none; }
.mod div { flex: 1; min-width: 0; }
.mod p { font-size: 13px; color: #9b948a; }
.mod small { font-size: 12px; color: #77717c; }
.mod button { flex: none; padding: 10px 16px; background: var(--accent); color: #1a1307; font-weight: 800; }
.mod button:disabled { background: #26222b; color: #9b948a; cursor: default; }
#more { width: 100%; padding: 11px; background: #1d1a21; }
#storeVersions { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
#storeVersions button { padding: 9px 0; background: #1d1a21; font-size: 13px; }
#storeVersions button.on { background: var(--accent); color: #1a1307; }
/* новое оформление: плоские панели, компактные кнопки */
body { background: #0e0d11; font-size: 14px; }
.wrap { gap: 8px; padding: 0 8px 8px; grid-template-columns: 56px 1fr 240px; }
aside, main, section, #store section, #library section { border-radius: 14px; }
.wrap > aside button { width: 36px; height: 36px; display: grid; place-items: center; border-radius: 10px; }
h2 { font-size: 13px; }
::-webkit-scrollbar { width: 4px; height: 4px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: #ffffff26; border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: var(--accent); }
::-webkit-scrollbar-button { display: none; }
main { justify-content: flex-start; gap: 8px; padding: 14px; overflow: auto; }
main > * { flex-shrink: 0; }
.cube { width: 68px; height: 68px; margin: 28px auto 30px; border-radius: 14px; }
#play { padding: 11px 34px; font-size: 14px; border-radius: 10px; }
#switch { width: 42px; font-size: 17px; border-radius: 10px; }
#bar { width: 50%; height: 4px; }
#popular { width: 100%; margin-top: 8px; }
#popular h2 { margin-bottom: 8px; }
.mod { gap: 12px; padding: 9px 12px; margin-bottom: 6px; border-radius: 10px; background: #19181e; text-align: left; }
.mod img { width: 40px; height: 40px; border-radius: 8px; }
.mod b { font-size: 14px; }
.mod p { font-size: 12px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.mod .stats { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; padding: 0; background: none; flex: none; }
.mod small { white-space: pre; font-size: 11px; }
.mod button { padding: 6px 12px; font-size: 12px; border-radius: 8px; }
#account, #appId, #library .add, #toPlay, #more { padding: 7px; font-size: 13px; border-radius: 8px; }
#list button, #storeVersions button { padding: 6px 0; font-size: 12px; border-radius: 8px; }
.file { padding: 7px 10px; border-radius: 8px; }
#query { padding: 9px 12px; font-size: 14px; border-radius: 10px; }
main::before { opacity: .4; }
#mine { margin-top: 14px; }
#mineList p { padding: 7px 10px; margin-bottom: 4px; border-radius: 8px; background: #19181e; font-size: 12px; color: #b7b0a4; overflow-wrap: anywhere; }
/* главная: три маленькие карточки внизу */
.cube { width: 120px; height: 120px; border-radius: 22px; margin: auto; }
main #popular { margin-top: auto; }
#popularList { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
#popularList .mod { margin: 0; padding: 8px; gap: 8px; flex-wrap: wrap; }
#popularList img { width: 28px; height: 28px; }
#popularList p, #popularList small { display: none; }
#popularList .mod b { display: block; font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
#popularList .stats { width: 100%; align-items: stretch; }
#popularList .mod button { padding: 4px; }
/* сборки */
#library { display: flex; flex-direction: column; background: #141217; border-radius: 14px; padding: 12px; overflow: auto; }
#buildsView[hidden], #filesView[hidden] { display: none; }
.toolbar { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.toolbar input { flex: 1; min-width: 0; }
.toolbar button { padding: 9px 14px; background: #1d1a21; font-size: 13px; }
#buildQuery, #query, #versionQuery { padding: 9px 12px; border: 0; outline: none; border-radius: 10px; background: #1d1a21; color: #f2ecdf; font-size: 13px; }
#builds { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 10px; }
.build { padding: 12px; border-radius: 12px; background: #19181e; font-size: 12px; color: #9b948a; }
.build.on { background: #211f27; }
.buildHead { display: flex; gap: 10px; margin-bottom: 10px; cursor: pointer; }
.buildHead div { flex: 1; min-width: 0; }
.buildHead b { display: block; color: #f2ecdf; font-size: 13px; }
.gem { flex: none; width: 24px; height: 24px; margin: 6px; border-radius: 6px; transform: rotate(45deg); background: linear-gradient(135deg, var(--light), var(--dark)); }
.tag { display: inline-block; margin-top: 4px; padding: 1px 6px; border-radius: 5px; background: #29262f; font-size: 11px; }
.dots { align-self: flex-start; padding: 0 6px; }
.build p { margin-bottom: 4px; }
.buildRow { display: flex; gap: 6px; margin-top: 10px; }
.go { flex: 1; padding: 7px; background: var(--accent); color: #1a1307; font-weight: 800; border-radius: 8px; }
.plus { width: 34px; background: #29262f; color: var(--accent); border-radius: 8px; font-size: 17px; }
.columns { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
#library .columns section { background: #19181e; }
/* фильтры модов */
#store { grid-template-columns: 1fr 250px; }
#query { flex: 1; }
.source { padding: 9px; margin-bottom: 14px; border-radius: 10px; background: #1d1a21; text-align: center; font-weight: 800; color: #4fd18b; }
.filters h3 { display: flex; justify-content: space-between; margin: 12px 0 8px; font-size: 13px; font-weight: 600; color: #9b948a; }
.chips { display: grid; gap: 6px; }
.chips.two { grid-template-columns: 1fr 1fr; }
.chips.three { grid-template-columns: repeat(3, 1fr) !important; margin-top: 8px; }
.chips button, #storeVersions button { padding: 7px 2px; background: #1d1a21; font-size: 12px; border-radius: 8px; }
.chips button.on, #storeVersions button.on { background: var(--accent); color: #1a1307; }
#versionQuery { width: 100%; }
.link { width: 100%; padding: 8px; font-size: 12px; color: #77717c; }
/* блик */
.glint { position: relative; overflow: hidden; }
.glint::after { content: ""; position: absolute; top: 0; bottom: 0; left: -60%; width: 40%; pointer-events: none;
  background: linear-gradient(100deg, transparent, #ffffffa0, transparent); animation: glint 3.2s ease-in-out infinite; }
.glint:disabled::after { display: none; }
@keyframes glint { 0%, 55% { left: -60%; } 100% { left: 160%; } }
@media (prefers-reduced-motion: reduce) { .glint::after { display: none; } }
/* тени у всех кнопок */
#switch, .go, .plus, .mod button, .toolbar button, .chips button, #storeVersions button, .file,
#library .add, #more, #account, .wrap > aside button.on {
  box-shadow: 0 4px 12px #00000070, inset 0 1px 0 #ffffff14; }
.go, .mod button:not(:disabled), .chips button.on, #storeVersions button.on {
  box-shadow: 0 5px 16px color-mix(in srgb, var(--accent) 40%, transparent), inset 0 1px 0 #ffffff55; }
.plus { display: grid; place-items: center; }
/* гранёный ромб с монограммой */
.cube, .gem { position: relative; background: conic-gradient(from -45deg,
  var(--light) 0 90deg, var(--accent) 0 180deg, var(--dark) 0 270deg, var(--accent) 0); }
.cube::before, .gem::before { content: ""; position: absolute; inset: 18%; border-radius: 18%;
  background: linear-gradient(135deg, var(--light), var(--accent) 50%, var(--dark));
  box-shadow: 0 0 0 1px #ffffff55, 0 3px 10px #00000055; }
.cube::after, .gem::after { content: "SV"; position: absolute; inset: 0; display: grid; place-items: center;
  transform: rotate(-45deg); font: 700 30px Unbounded, sans-serif; color: #17130c; text-shadow: 0 1px 0 #ffffff66; }
.gem::after { font-size: 8px; }
.mod button:not(:disabled):hover { background: #3ecf6e; color: #06210f;
  box-shadow: 0 5px 16px #3ecf6e66, inset 0 1px 0 #ffffff55; }
.mod button { transition: background .2s, box-shadow .2s; }
/* главная */
.cube { width: 84px; height: 84px; margin: auto; flex-shrink: 0; }
.cube::after { font-size: 21px; }
main #popular { margin-top: 0; }
#stats, #quick { width: 100%; }
#stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-top: auto; }
#stats div, .server { background: #19181ee8; border-radius: 10px; box-shadow: 0 4px 12px #00000070; }
#stats div { padding: 8px; text-align: center; font-size: 11px; color: #9b948a; }
#stats b { display: block; font-size: 16px; color: var(--accent); }
#quick h2 { margin-bottom: 6px; }
#serverList { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.server { display: flex; align-items: center; gap: 6px; padding: 8px 10px; }
.server span { flex: 1; min-width: 0; }
.server b { display: block; font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.server small { font-size: 11px; color: #9b948a; }
.server .go { flex: none; width: 32px; }
.remove { padding: 4px; color: #77717c; }
#serverInput { width: 100%; margin-top: 6px; padding: 7px 10px; border: 0; outline: none; border-radius: 8px; background: #19181ee8; color: #f2ecdf; font-size: 12px; }
/* плавность */
main:not([hidden]), #library:not([hidden]), #store:not([hidden]) { animation: show .25s ease; }
@keyframes show { from { opacity: 0; transform: translateY(6px); } }
.build, .mod { transition: transform .15s; }
.build:hover, #results .mod:hover { transform: translateY(-2px); }
main { gap: 5px; padding: 8px 14px; }
/* спокойная главная: только логотип и запуск по центру */
main { justify-content: center; gap: 14px; overflow: hidden; }
.cube { width: 110px; height: 110px; margin: 0 0 44px; }
.cube::after { font-size: 28px; }
#play { padding: 14px 48px; font-size: 16px; }
#bar { visibility: hidden; }
#bar.busy { visibility: visible; }
#side { display: flex; flex-direction: column; gap: 14px; overflow: auto; }
#side > * { flex-shrink: 0; margin: 0; }
#side h2 { margin-bottom: 8px; }
#side #popularList { grid-template-columns: minmax(0, 1fr); }
#side #popularList .mod { flex-wrap: nowrap; box-shadow: none; }
#side #popularList .mod > div { flex: 1; min-width: 0; }
#side #popularList .stats { width: auto; flex: none; }
#side #popularList .mod button { padding: 4px 8px; font-size: 11px; box-shadow: none; }
#side #serverList { grid-template-columns: 1fr; }
#side .server, #side #serverInput { box-shadow: none; }
#side #appearance { margin-top: auto; padding: 0; background: none; }
#colorToggle { display: flex; justify-content: space-between; align-items: center; width: 100%; padding: 9px 12px; background: #1d1a21; font-size: 13px; }
#colorToggle i { width: 18px; height: 18px; border-radius: 6px; background: var(--accent); }
#colorPanel { padding-top: 10px; }
#colorPanel[hidden] { display: none; }
#colorPanel > :first-child:has(#colorPreview) { display: none; }
/* снег */
.flake { position: absolute; top: -20px; z-index: -1; font-style: normal; color: #eef4ff; pointer-events: none;
  animation: snow linear infinite; }
@keyframes snow { 50% { translate: var(--drift) 340px; } to { translate: 0 720px; rotate: 360deg; } }
/* цвет на главном экране */
main #appearance { position: absolute; top: 12px; right: 12px; width: 220px; margin: 0; padding: 0; background: none; z-index: 2; }
main #colorToggle { margin-left: auto; width: auto; gap: 10px; }
main #colorPanel { margin-top: 8px; padding: 12px; border-radius: 12px; background: #1a171ef2; box-shadow: 0 10px 30px #000000a0; animation: show .2s ease; }
/* плавные нажатия */
button, .build, .mod, input { transition: transform .18s ease, background-color .2s, box-shadow .2s, filter .2s, color .2s; }
button:not(:disabled):active { transform: scale(.93); transition-duration: .06s; }
@media (prefers-reduced-motion: reduce) { .flake { display: none; } }
/* одинаковые карточки: название в одну строку, кнопки прижаты к низу */
.build { display: flex; flex-direction: column; min-width: 0; }
.buildRow { margin-top: auto; padding-top: 10px; }
.buildHead b { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-size: 13px; }
.buildHead { gap: 6px; }
/* один шрифт в выборе цвета */
#appearance, #appearance *, body, body *, button, input, h2, .pywebview-drag-region { font-family: Manrope, "Segoe UI", sans-serif !important; letter-spacing: normal; }
.account-action { width:100%; padding:9px 10px; margin:0 0 7px; border-radius:9px; background:#1d1a21; color:#e9e3ed; text-align:left; font-size:12px; font-weight:700; box-shadow:0 5px 15px #0008, inset 0 1px 0 #ffffff12; transition:background .2s, box-shadow .2s, transform .18s; }
.account-action:hover { background:color-mix(in srgb,var(--accent) 17%,#1d1a21); box-shadow:0 6px 18px color-mix(in srgb,var(--accent) 22%,transparent), inset 0 1px 0 #ffffff20; }
#offlineName { width:100%; padding:9px 10px; margin:0 0 8px; border:1px solid #ffffff12; outline:none; border-radius:9px; background:#1b181f; color:#f2ecdf; font:500 12px Manrope,sans-serif; }
#offlineName:focus { border-color:var(--accent); box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 16%,transparent); }
#accountList { margin:0 0 9px; }
.account-action, .account-entry, #offlineName { box-sizing:border-box; width:100%; height:36px; min-height:36px; padding:0 11px; border-radius:10px; font:600 12px Manrope,"Segoe UI",sans-serif !important; letter-spacing:0 !important; }
.account-action { display:flex; align-items:center; }
.account-entry { position:relative; display:flex; align-items:center; gap:8px; margin:0 0 7px; overflow:hidden; background:linear-gradient(110deg,#211d25,#1a171e); border:1px solid #ffffff0d; box-shadow:0 4px 12px #0006,inset 0 1px 0 #ffffff0c; }
.account-entry-name { flex:1; min-width:0; height:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; text-align:left; font:600 12px Manrope,"Segoe UI",sans-serif; }
.account-entry-type { color:#a9a0ad; font-size:10px; font-weight:500; }
.account-entry.active { border-color:color-mix(in srgb,var(--accent) 55%,#ffffff18); background:linear-gradient(105deg,color-mix(in srgb,var(--accent) 20%,#211d25),#1a171e 72%); box-shadow:0 0 16px color-mix(in srgb,var(--accent) 12%,transparent),inset 0 1px 0 #ffffff20; }
.account-entry::after { content:""; position:absolute; inset:-45% auto -45% -55%; width:35%; transform:skewX(-22deg); background:linear-gradient(90deg,transparent,#ffffff25,transparent); pointer-events:none; }
.account-entry:hover::after { animation:account-glint .8s ease; }
@keyframes account-glint { from { left:-55%; } to { left:125%; } }
.account-entry-remove { flex:none; width:22px; height:22px; border-radius:7px; color:#a99eaa; font-size:14px; }
.account-entry-remove:hover { color:#fff; background:#ffffff18; }
</style>

<header>
  <div class="pywebview-drag-region">School Visuals</div>
  <button id="min" title="Свернуть">&#8211;</button>
  <button id="close" title="Закрыть">&#10005;</button>
</header>
<div class="wrap">
  <aside>
    <button id="homeTab" class="tab on" title="Главная"><svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 11l9-7 9 7M5 10v10h14V10"/></svg></button>
    <button id="libraryTab" class="tab" title="Версии, моды, ресурспаки"><svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h6l2 2h10v11H3z"/></svg></button>
    <button id="modsTab" class="tab" title="Скачать моды"><svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 4h4v3h4v4h3v4h-3v5H5v-5h3v-4H5V7h4z"/></svg></button>
    <button id="logout" title="Выйти из аккаунта"><svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 4H5v16h5M15 8l4 4-4 4M19 12H9"/></svg></button>
  </aside>
  <main>
    <div class="cube"></div>
    <div class="playRow"><button id="play" class="glint"></button><button id="switch" title="Сменить версию">&#8644;</button></div>
    <div id="bar"><div id="fill"></div></div>
    <div id="status">Готов к запуску</div>
    
    
    <div id="appearance">
      <button id="colorToggle">Цвет оформления <i></i></button>
      <div id="colorPanel" hidden>
        <div class="appearance-head"><span>Цвет оформления</span><i id="colorPreview"></i></div>
        <input id="hue" type="range" min="0" max="360" value="42" aria-label="Оттенок оформления">
        <div class="color-swatches" id="colorSwatches">
          <button class="color-swatch" data-color="#d4af62" style="background:#d4af62" title="Золото"></button>
          <button class="color-swatch" data-color="#b98b9b" style="background:#b98b9b" title="Розовый"></button>
          <button class="color-swatch" data-color="#8f9bc7" style="background:#8f9bc7" title="Лавандовый"></button>
          <button class="color-swatch" data-color="#72a99a" style="background:#72a99a" title="Мятный"></button>
          <button class="color-swatch" data-color="#c77d68" style="background:#c77d68" title="Медный"></button>
          <button class="color-swatch" data-color="#9a83bd" style="background:#9a83bd" title="Фиолетовый"></button>
          <button class="color-swatch" data-color="#6f9fc0" style="background:#6f9fc0" title="Голубой"></button>
          <button class="color-swatch" data-color="#a3a17a" style="background:#a3a17a" title="Оливковый"></button>
          <button class="color-swatch" data-color="#c66f86" style="background:#c66f86" title="Малиновый"></button>
          <button class="color-swatch" data-color="#8eaa70" style="background:#8eaa70" title="Зелёный"></button>
          <button class="color-swatch" data-color="#bd8d62" style="background:#bd8d62" title="Песочный"></button>
          <button class="color-swatch" data-color="#8d929c" style="background:#8d929c" title="Серый"></button>
        </div>
        <input id="colorHex" maxlength="7" value="#D4AF62" spellcheck="false" aria-label="HEX цвет">
      </div>
      </div>
  </main>
  <div id="library" hidden>
    <div id="buildsView">
      <div class="toolbar"><input id="buildQuery" placeholder="Поиск сборок"><button id="openRoot">Папка версий</button></div>
      <div id="builds"></div>
    </div>
    <div id="filesView" hidden>
      <div class="toolbar"><button id="back">← Сборки</button><b id="filesTitle"></b></div>
      <div class="columns">
        <section><h2>Моды</h2><button class="add" data-add="mods">+ Добавить .jar</button><div id="mods"></div></section>
        <section><h2>Ресурспаки</h2><button class="add" data-add="resourcepacks">+ Добавить .zip</button><div id="resourcepacks"></div></section>
      </div>
    </div>
  </div>
  <div id="store" hidden>
    <section class="storeMain">
      <div class="toolbar"><b>Моды</b><input id="query" placeholder="Поиск по Modrinth..."></div>
      <p id="storeNote"></p>
      <div id="results"></div>
      <button id="more">Показать ещё</button>
    </section>
    <section class="filters">
      <div class="source">Modrinth</div>
      <h3>Категории <span id="catCount"></span></h3>
      <div id="categories" class="chips two"></div>
      <button class="link" id="moreCats">Смотреть ещё</button>
      <h3>Версии игры</h3>
      <input id="versionQuery" placeholder="Найти версию">
      <div id="storeVersions" class="chips three"></div>
      <button class="link" id="moreVersions">Смотреть ещё</button>
    </section>
  </div>
  <section id="side">
    <h2>Аккаунт</h2>
    <div id="accountList"></div>
    <button id="account" class="account-action glint">Войти через Microsoft</button>
    <button id="offlineAccount" class="account-action">＋ Оффлайн-аккаунт</button>
    <input id="offlineName" maxlength="16" placeholder="Ник для оффлайн-игры" hidden>
    <input id="appId" placeholder="Application ID и Enter" hidden>
      <div id="popular"><h2 id="popularTitle">Популярные моды</h2><div id="popularList"></div></div>
    <div id="quick"><h2>Быстрая игра</h2><div id="serverList"></div><input id="serverInput" placeholder="Добавить сервер: адрес и Enter"></div>
  </section>
</div>

<script>
const $ = id => document.getElementById(id);
const versions = ["26.3", "26.2", "26.1.2", "26.1.1", "26.1", "1.21.11", "1.21.10",
                  "1.21.9", "1.21.8", "1.21.7", "1.21.6", "1.21.5", "1.21.4"].map(n => n + " Fabric");
let chosen = versions[0];

function setStatus(text) { $("status").textContent = text; }

function draw() {
  $("play").textContent = "Запустить " + chosen.split(" ")[0];
}
draw();

$("play").onclick = () => pywebview.api.play(chosen);

async function showAccount() {
  const accounts = await pywebview.api.account_list();
  const active = accounts.find(a => a.active);
  $("account").textContent = active && active.mode === "microsoft" ? "✓ " + active.name + " · Microsoft" : "＋ Войти через Microsoft";
  $("offlineAccount").textContent = "＋ Добавить оффлайн-аккаунт";
  $("accountList").innerHTML = "";
  accounts.forEach(account => {
    const row = document.createElement("div");
    row.className = "account-entry" + (account.active ? " active" : "");
    const choose = document.createElement("button");
    choose.className = "account-entry-name";
    choose.textContent = (account.active ? "✓ " : "") + account.name;
    choose.title = "Выбрать аккаунт " + account.name;
    choose.onclick = () => pywebview.api.select_account(account.id).then(showAccount);
    const type = document.createElement("span");
    type.className = "account-entry-type";
    type.textContent = account.mode === "offline" ? "Оффлайн" : "Microsoft";
    const remove = document.createElement("button");
    remove.className = "account-entry-remove";
    remove.textContent = "×";
    remove.title = "Удалить аккаунт";
    remove.onclick = () => pywebview.api.remove_account(account.id).then(showAccount);
    row.append(choose, type, remove);
    $("accountList").append(row);
  });
}
$("account").onclick = async () => {
  if (!await pywebview.api.has_id()) { $("appId").hidden = false; $("appId").focus(); return; }
  pywebview.api.login();
};
$("appId").onkeydown = async event => {
  if (event.key !== "Enter" || !$("appId").value.trim()) return;
  await pywebview.api.set_id($("appId").value);
  $("appId").hidden = true;
  pywebview.api.login();
};
window.addEventListener("pywebviewready", showAccount);
$("offlineAccount").onclick = () => {
  $("offlineName").hidden = false;
  $("offlineName").value = "";
  $("offlineName").focus();
};
$("offlineName").onkeydown = async event => {
  if (event.key === "Escape") { $("offlineName").hidden = true; return; }
  if (event.key !== "Enter") return;
  try {
    const name = await pywebview.api.set_offline($("offlineName").value);
    $("offlineName").hidden = true;
    await showAccount();
    setStatus("Оффлайн-аккаунт " + name + " добавлен");
  } catch (error) { setStatus(String(error)); }
};

function setProgress(percent) { $("bar").classList.toggle("busy", percent > 0); $("fill").style.width = percent + "%"; }

for (let i = 0; i < 36; i++) {
  const flake = el_("i", "flake");
  flake.textContent = "❄";
  flake.style.left = Math.random() * 100 + "%";
  flake.style.fontSize = 8 + Math.random() * 12 + "px";
  flake.style.opacity = 0.3 + Math.random() * 0.6;
  flake.style.animationDuration = 7 + Math.random() * 9 + "s";
  flake.style.animationDelay = -Math.random() * 16 + "s";
  flake.style.setProperty("--drift", Math.random() * 120 - 60 + "px");
  document.querySelector("main").append(flake);
}
function el_(tag, className) {
  const node = document.createElement(tag);
  node.className = className;
  return node;
}

async function showFiles(kind) {
  const version = chosen;
  const files = await pywebview.api.files(version, kind);
  if (version !== chosen) return;
  $(kind).replaceChildren(...files.map(file => {
    const item = document.createElement("button");
    item.className = "file" + (file.on ? " on" : "");
    item.textContent = file.name.replace(".disabled", "");
    item.title = file.on ? "Нажми, чтобы выключить" : "Нажми, чтобы включить";
    item.onclick = async () => { await pywebview.api.toggle(version, kind, file.name); showFiles(kind); };
    return item;
  }));
  if (!files.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "Пока пусто";
    $(kind).append(empty);
  }
}
function showAll() { showFiles("mods"); showFiles("resourcepacks"); }

let builds = [];
function ago(time) {
  if (!time) return "Ещё не запускали";
  const hours = Math.floor((Date.now() / 1000 - time) / 3600);
  return hours < 1 ? "Играли только что" : hours < 24 ? "Играли " + hours + " ч назад" : "Играли " + Math.floor(hours / 24) + " дн. назад";
}
function drawBuilds() {
  const text = $("buildQuery").value.trim();
  $("builds").replaceChildren(...builds.filter(b => b.version.includes(text)).map(b => {
    const number = b.version.split(" ")[0];
    const box = el("div", "build" + (b.version === chosen ? " on" : ""));
    const head = el("div", "buildHead");
    const title = el("div", "");
    title.append(el("b", "", "School Visuals " + number), el("span", "tag", "Fabric " + number));
    const dots = el("button", "dots", "⋯");
    dots.title = "Моды и ресурспаки";
    dots.onclick = () => openFiles(b.version);
    head.append(el("i", "gem"), title, dots);
    const minutes = Math.floor(b.seconds / 60);
    const row = el("div", "buildRow");
    const play = el("button", "go glint", "▷ Играть");
    play.onclick = () => { chosen = b.version; draw(); openTab("home"); pywebview.api.play(chosen); };
    const plus = el("button", "plus", "+");
    plus.title = "Добавить моды";
    plus.onclick = () => { chosen = b.version; draw(); openTab("store"); };
    const folder = el("button", "plus");
    folder.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M3 6h6l2 2h10v11H3z"/></svg>';
    folder.title = "Открыть папку mods";
    folder.onclick = () => pywebview.api.open_mods(b.version);
    row.append(play, folder, plus);
    box.append(head, el("p", "", ago(b.last)), el("p", "", "Время в игре: " + Math.floor(minutes / 60) + " ч " + minutes % 60 + " мин"),
               el("p", "", "Модов: " + b.mods), row);
    head.firstChild.onclick = title.onclick = () => { chosen = b.version; draw(); openTab("home"); };
    return box;
  }));
}
async function openBuilds() {
  $("buildsView").hidden = false;
  $("filesView").hidden = true;
  builds = await pywebview.api.builds(versions);
  drawBuilds();
}
function openFiles(version) {
  chosen = version;
  draw();
  $("buildsView").hidden = true;
  $("filesView").hidden = false;
  $("filesTitle").textContent = "School Visuals " + version.split(" ")[0];
  showAll();
}
$("buildQuery").oninput = drawBuilds;
$("back").onclick = openBuilds;
$("openRoot").onclick = () => pywebview.api.open_root();
document.querySelectorAll("[data-add]").forEach(b => b.onclick = async () => {
  await pywebview.api.add(chosen, b.dataset.add);
  showFiles(b.dataset.add);
});
function openTab(tab) {
  const name = tab === true ? "library" : tab || "home";
  $("library").hidden = name !== "library";
  $("store").hidden = name !== "store";
  $("side").hidden = name !== "home";
  document.querySelector("main").hidden = name !== "home";
  for (const [id, key] of [["homeTab", "home"], ["libraryTab", "library"], ["modsTab", "store"]])
    $(id).classList.toggle("on", name === key);
  if (name === "library") openBuilds();
  if (name === "store") openStore();
  if (name === "home") loadPopular();
}

let offset = 0, request = 0, timer;
function el(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text || "";
  return node;
}
const short = n => new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n);
let popular = 0;
async function loadPopular() {
  const current = ++popular, version = chosen;
  $("popularTitle").textContent = "Популярные моды";
  $("popularList").replaceChildren(el("p", "", "Загружаю..."));
  try {
    const mods = await pywebview.api.search(version, "", 0);
    if (current !== popular) return;
    $("popularList").replaceChildren(...mods.slice(0, 3).map(mod => card(mod, version)));
  } catch (error) {
    if (current === popular) $("popularList").replaceChildren(el("p", "", "Нет связи с Modrinth"));
  }
}
window.addEventListener("pywebviewready", () => setTimeout(loadPopular, 100));

async function loadServers() {
  const list = await pywebview.api.servers();
  $("serverList").replaceChildren(...list.map(address => {
    const row = el("div", "server");
    const online = el("small", "", "проверяю...");
    const info = el("span", "");
    info.append(el("b", "", address), online);
    const join = el("button", "go glint", "▷");
    join.title = "Запустить и зайти на сервер";
    join.onclick = () => pywebview.api.play(chosen, address);
    const remove = el("button", "remove", "✕");
    remove.title = "Убрать из списка";
    remove.onclick = async () => { await pywebview.api.remove_server(address); loadServers(); };
    row.append(info, join, remove);
    pywebview.api.ping(address).then(n => online.textContent = n === null || n === undefined ? "нет данных об онлайне" : "● " + n + " онлайн");
    return row;
  }));
}
$("serverInput").onkeydown = async event => {
  if (event.key !== "Enter") return;
  await pywebview.api.add_server($("serverInput").value);
  $("serverInput").value = "";
  loadServers();
};
window.addEventListener("pywebviewready", () => setTimeout(() => { loadServers(); }, 100));

function card(mod, version) {
  const row = el("div", "mod");
  const icon = el("img", "");
  if (mod.icon) icon.src = mod.icon;
  icon.alt = "";
  const info = el("div", "");
  info.append(el("b", "", mod.title), el("p", "", mod.text));
  const button = el("button", "glint", mod.installed ? "Установлено" : "Установить");
  button.disabled = mod.installed;
  button.onclick = async () => {
    button.disabled = true;
    button.textContent = "Скачиваю...";
    const error = await pywebview.api.install_mod(version, mod.id);
    button.textContent = error ? "Установить" : "Установлено";
    button.disabled = !error;
    $("storeNote").textContent = error || mod.title + " установлен для " + version;
    if (error) button.title = error;
  };
  const side = el("span", "stats");
  const numbers = el("small", "", "⤓ " + short(mod.downloads) + "   ♡ " + short(mod.likes));
  numbers.title = "Скачивания и подписчики на Modrinth";
  side.append(numbers, button);
  row.append(icon, info, side);
  return row;
}
async function search(append) {
  const current = ++request, version = chosen;
  offset = append ? offset + 20 : 0;
  if (!append) $("results").replaceChildren();
  $("more").hidden = true;
  $("storeNote").textContent = "Загружаю...";
  try {
    const mods = await pywebview.api.search(version, $("query").value.trim(), offset, category);
    if (current !== request) return;
    $("results").append(...mods.map(mod => card(mod, version)));
    $("storeNote").textContent = mods.length || append ? "Установка в " + version : "Ничего не найдено";
    $("more").hidden = mods.length < 20;
  } catch (error) {
    if (current === request) $("storeNote").textContent = "Нет связи с Modrinth, проверь интернет";
  }
}
const categoryNames = [["food", "Еда"], ["decoration", "Косметика"], ["adventure", "Приключения"], ["optimization", "Оптимизация"],
  ["utility", "Утилиты"], ["equipment", "Снаряжение"], ["mobs", "Мобы"], ["library", "Библиотеки"], ["magic", "Магия"], ["storage", "Хранение"]];
let category = "", allCats = false, allVersions = false;
function drawFilters() {
  $("catCount").textContent = categoryNames.length + " шт.";
  $("categories").replaceChildren(...categoryNames.slice(0, allCats ? categoryNames.length : 4).map(([id, name]) => {
    const item = el("button", id === category ? "on" : "", name);
    item.onclick = () => { category = category === id ? "" : id; drawFilters(); search(false); };
    return item;
  }));
  const text = $("versionQuery").value.trim();
  const list = versions.filter(v => v.split(" ")[0].includes(text));
  let shown = allVersions || text ? list : list.slice(0, 6);
  if (!text && !shown.includes(chosen)) shown = [chosen, ...shown.slice(0, 5)];
  $("storeVersions").replaceChildren(...shown.map(v => {
    const item = el("button", v === chosen ? "on" : "", v.split(" ")[0]);
    item.onclick = () => { chosen = v; draw(); drawFilters(); search(false); };
    return item;
  }));
  $("moreCats").textContent = allCats ? "Свернуть" : "Смотреть ещё";
  $("moreVersions").textContent = allVersions ? "Свернуть" : "Смотреть ещё";
}
function openStore() { drawFilters(); search(false); }
$("versionQuery").oninput = drawFilters;
$("moreCats").onclick = () => { allCats = !allCats; drawFilters(); };
$("moreVersions").onclick = () => { allVersions = !allVersions; drawFilters(); };
$("query").oninput = () => { clearTimeout(timer); timer = setTimeout(() => search(false), 400); };
$("more").onclick = () => search(true);
$("modsTab").onclick = () => openTab("store");
$("switch").onclick = () => openTab("library");
$("homeTab").onclick = () => openTab(false);
$("libraryTab").onclick = () => openTab(true);
$("logout").onclick = () => pywebview.api.logout();
function paint(color, persist = true) {
  if (!/^#[0-9a-fA-F]{6}$/.test(color)) return;
  color = color.toLowerCase();
  document.documentElement.style.setProperty("--accent", color);
  $("colorPreview").style.background = color;
  $("colorHex").value = color.toUpperCase();
  document.querySelectorAll(".color-swatch").forEach(button => button.classList.toggle("active", button.dataset.color.toLowerCase() === color));
  if (persist) pywebview.api.set_color(color);
}
function hueColor(hue) {
  const h=Number(hue), s=42, l=59, a=s*Math.min(l,100-l)/100;
  const f=n=>{const k=(n+h/30)%12,c=l-a*Math.max(-1,Math.min(k-3,9-k,1));return Math.round(2.55*c).toString(16).padStart(2,"0");};
  return "#"+f(0)+f(8)+f(4);
}
$("hue").oninput = () => paint(hueColor($("hue").value));
$("colorSwatches").onclick = event => { const button=event.target.closest("[data-color]"); if(button) paint(button.dataset.color); };
$("colorHex").addEventListener("change", () => {
  const value=$("colorHex").value.trim();
  if(/^#[0-9a-fA-F]{6}$/.test(value)) paint(value);
  else $("colorHex").value=getComputedStyle(document.documentElement).getPropertyValue("--accent").trim().toUpperCase();
});
$("colorToggle").onclick = () => { $("colorPanel").hidden = !$("colorPanel").hidden; };
$("min").onclick = () => pywebview.api.minimize();
$("close").onclick = () => pywebview.api.close();
window.addEventListener("pywebviewready", async () => {
  const data = await pywebview.api.settings();
  if (versions.includes(data.version)) chosen = data.version;
  if (data.color) paint(data.color, false);
  else paint("#d4af62", false);
  draw();
});
</script>
"""

api = Api()
api._window = webview.create_window("School Visuals", html=HTML, js_api=api, width=1100, height=700, min_size=(1000, 640),
                                    frameless=True, easy_drag=False, background_color="#0b0a0d")
webview.start()
