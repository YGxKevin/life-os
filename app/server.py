#!/usr/bin/env python3
"""LIFE//OS Life Dashboard 本機伺服器。

- 提供看板網頁（這個資料夾內的靜態檔）
- GET  /api/state  讀取 data.json（還沒有資料時回傳 null）
- PUT  /api/state  把看板目前的資料寫回 data.json（每天第一次寫入前，先備份到 backups/）
- GET  /api/rev    只回傳目前的版本號與存檔時間（給多裝置同步用，很輕）
- GET  /api/ledger 帳本（真實的錢，ledger.json）；POST /api/ledger/import（記帳本匯出的 xlsx）、/api/ledger/ops {ops}
- GET  /api/sounds 列出 sounds/ 資料夾裡的音檔 [{n: 檔名, v: 版本}]（音效庫：把 mp3/wav/ogg/m4a 丟進去就會出現在音色清單）
  POST /api/sounds?name=檔名（內容＝音檔本身，最多 8 MB，同名自動加編號）、/api/sounds/rename {from, to}、
  /api/sounds/delete {name}（移到 sounds/.trash，可以復原）、/api/sounds/restore {name}
- GET  /api/update 版本與自動更新狀態；POST /api/update 立刻檢查更新（只有 Windows 版、由 boot.py 啟動時才會更新）
- POST /api/quit   關掉伺服器（boot.py 啟動時才有，給「關閉看板」用）
- GET  /api/lan    手機連線狀態；POST /api/lan {"on": true/false} 開關（只有電腦本機能改，改完自動重開）；GET /api/lan/qr.svg 手機掃的 QR code
  手機連線（只有 Windows 版）：開了就聽所有網卡，同一個 Wi-Fi 的手機掃 QR code 進來。網址帶一組鑰匙 ?k=，
  第一次進來換成 cookie；沒有鑰匙的一律擋掉（同一個 Wi-Fi 的其他人看不到資料）。關掉再打開會換新鑰匙，舊手機要重掃。

多裝置：每次存檔都會蓋上版本號 _rev 與時間戳 _savedAt。
裝置存檔時要附上它載入時的版本號；如果這期間別的裝置已經存過（版本號對不上），
就回 409 拒絕，避免用舊資料把別人剛存的蓋掉。

只聽 127.0.0.1，不直接對外開放。要給手機／其他電腦用，請用 Tailscale Serve 轉進來
（見「部署到常駐Mac.command」）。用法：python3 server.py [port] [--port N] [--data 資料夾]
--data：data.json 和 backups/ 放哪裡（預設跟程式同一個資料夾）。Windows 版放在程式旁邊的 data/，更新程式不會動到它。
"""
import argparse
import datetime
import gzip
import hashlib
import hmac
import secrets
from http.cookies import SimpleCookie
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import unicodedata
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

for _n in ("stdout", "stderr"):                    # pythonw（Windows 沒有主控台）時 sys.stderr 是 None，寫 log 會出錯
    if getattr(sys, _n) is None:
        setattr(sys, _n, open(os.devnull, "w", encoding="utf-8"))

ROOT = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
_ap = argparse.ArgumentParser(add_help=False)
_ap.add_argument("pos_port", nargs="?", type=int)
_ap.add_argument("--port", type=int)
_ap.add_argument("--data")
ARGS, _ = _ap.parse_known_args()
PORT = ARGS.port or ARGS.pos_port or int(os.environ.get("KOS_PORT") or 4173)
DATA_DIR = os.path.realpath(ARGS.data or os.environ.get("KOS_DATA") or ROOT)
DATA = os.path.join(DATA_DIR, "data.json")
BACKUPS = os.path.join(DATA_DIR, "backups")
SOUNDS = os.path.join(ROOT, "sounds")
AUDIO_EXT = (".mp3", ".wav", ".ogg", ".m4a")
TRASH = os.path.join(SOUNDS, ".trash")              # 刪掉的音檔先放這裡（可以復原），只留最近 30 個
MAX_SOUND = 8 * 1024 * 1024
MAX_BODY = 20 * 1024 * 1024
KEEP_BACKUPS = 30
LOCK = threading.RLock()                           # 讀寫 data.json 都要拿鎖：Windows 上檔案正被讀的時候不能換掉
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml", ".txt": "text/plain; charset=utf-8",
         ".woff2": "font/woff2", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4",
         ".png": "image/png", ".ico": "image/x-icon"}
ZIP_EXT = (".html", ".js", ".css", ".svg", ".txt")
STATIC_CACHE = {}   # 路徑 → (etag, 原始內容, gzip 內容)

# 允許的網址主機名：本機、Tailscale 的 *.ts.net 名稱與 100.64.0.0/10 位址。
# 其他名稱一律拒絕（擋掉惡意網頁用假網域打本機 API）。要額外放行可設環境變數 KOS_ALLOWED_HOSTS=a,b
TAILNET = ipaddress.ip_network("100.64.0.0/10")
EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("KOS_ALLOWED_HOSTS", "").split(",") if h.strip()}


def read_state():
    """回傳 data.json 的內容；檔案不存在回傳 None；格式壞掉丟 ValueError。"""
    with LOCK:
        if not os.path.exists(DATA):
            return None
        with open(DATA, "r", encoding="utf-8") as f:
            return json.load(f)


def replace_file(src, dst):
    """os.replace；Windows 上目的檔剛好被防毒軟體或備份程式打開時會失敗，等一下再試。"""
    for i in range(20):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.1)


def local_version():
    try:
        with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class Updater:
    """自動更新（Windows 版）：從 GitHub 最新的 release 抓 app.zip，核對 sha256，解到 app.next/，
    再結束伺服器（代碼 75）讓 boot.py 換上新版重開。新版開不起來，boot.py 會退回舊版並記下這一版不再裝。
    只有程式資料夾裡有 update.json、而且是 boot.py 啟動的（KOS_BOOT=1）才會動；Mac 上的正式主機不會自己更新。"""
    EVERY = 6 * 3600
    RESTART = 75

    def __init__(self):
        self.lock = threading.Lock()
        self.status, self.latest, self.error, self.checked = "idle", "", "", 0
        self.server = None
        self.exit_code = 0
        self.last_write = 0.0
        try:
            with open(os.path.join(ROOT, "update.json"), encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        self.api = cfg.get("api") or ("https://api.github.com/repos/%s/releases/latest" % cfg["repo"] if cfg.get("repo") else "")
        self.enabled = bool(self.api) and os.environ.get("KOS_BOOT") == "1"

    def info(self):
        return {"version": local_version(), "updatable": self.enabled, "status": self.status, "latest": self.latest,
                "error": self.error, "checked": int(self.checked)}

    @staticmethod
    def _ctx():
        ctx = ssl.create_default_context()
        if sys.platform == "darwin" and os.path.exists("/etc/ssl/cert.pem"):   # python.org 的 Mac 版沒帶憑證
            ctx.load_verify_locations("/etc/ssl/cert.pem")
        return ctx

    def _get(self, url, limit=40 * 1024 * 1024):
        req = urllib.request.Request(url, headers={"User-Agent": "LifeOS-Updater", "Accept": "application/vnd.github+json, */*"})
        with urllib.request.urlopen(req, timeout=30, context=self._ctx() if url.startswith("https") else None) as r:
            data = r.read(limit + 1)
        if len(data) > limit:
            raise ValueError("檔案太大")
        return data

    def _skipped(self):
        try:
            with open(os.path.join(DATA_DIR, "update-skip.txt"), encoding="utf-8") as f:
                return {x.strip() for x in f if x.strip()}
        except OSError:
            return set()

    def check(self):
        if not self.enabled:
            return self.info()
        with self.lock:
            if self.status == "staged":
                return self.info()
            try:
                rel = json.loads(self._get(self.api, 2 * 1024 * 1024))
                tag = str(rel.get("tag_name") or "").lstrip("v")
                self.latest, self.checked, self.error = tag, time.time(), ""
                if not tag or tag == local_version():
                    self.status = "latest"
                elif tag in self._skipped():
                    self.status = "skipped"
                else:
                    assets = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets") or []}
                    if not assets.get("app.zip") or not assets.get("app.zip.sha256"):
                        raise ValueError("release 少了 app.zip")
                    want = self._get(assets["app.zip.sha256"], 4096).decode("ascii", "replace").split()[0].lower()
                    data = self._get(assets["app.zip"])
                    if hashlib.sha256(data).hexdigest() != want:
                        raise ValueError("app.zip 的 sha256 不符")
                    self._stage(data, tag)
                    self.status = "staged"
                    threading.Thread(target=self._restart_when_idle, daemon=True).start()
            except (urllib.error.URLError, socket.timeout, ConnectionError, ssl.SSLError) as e:
                self.status, self.error = "offline", str(getattr(e, "reason", e))
            except Exception as e:               # 任何問題都不能讓看板停掉：記下來，下次再試
                self.status, self.error = "error", str(e)
            return self.info()

    def _stage(self, data, tag):
        nxt = os.path.join(os.path.dirname(ROOT), "app.next")
        shutil.rmtree(nxt, ignore_errors=True)
        base = os.path.realpath(nxt)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                t = os.path.realpath(os.path.join(nxt, name))
                if t != base and not t.startswith(base + os.sep):
                    raise ValueError("app.zip 裡有不安全的路徑")
            z.extractall(nxt)
        with open(os.path.join(nxt, "VERSION"), encoding="utf-8") as f:
            if f.read().strip() != tag:
                raise ValueError("app.zip 的版本號和 release 不一致")
        for n in ("index.html", "app.js", "style.css", "server.py"):
            if not os.path.isfile(os.path.join(nxt, n)):
                raise ValueError("app.zip 少了 " + n)
        if os.path.isdir(SOUNDS):                # 自己丟進 sounds/ 的音檔留著
            os.makedirs(os.path.join(nxt, "sounds"), exist_ok=True)
            for n in os.listdir(SOUNDS):
                if not os.path.exists(os.path.join(nxt, "sounds", n)):
                    shutil.copy2(os.path.join(SOUNDS, n), os.path.join(nxt, "sounds", n))
        if not os.path.exists(os.path.join(nxt, "update.json")) and os.path.exists(os.path.join(ROOT, "update.json")):
            shutil.copy2(os.path.join(ROOT, "update.json"), os.path.join(nxt, "update.json"))
        with open(os.path.join(nxt, ".ready"), "w", encoding="utf-8") as f:
            f.write(tag)

    def _restart_when_idle(self):
        """等 20 秒沒有存檔再重開（重開約 1 秒，看板會自己重連、換新版）"""
        while time.time() - self.last_write < 20:
            time.sleep(2)
        self.exit_code = self.RESTART
        if self.server:
            self.server.shutdown()

    def loop(self):
        time.sleep(20)
        while True:
            self.check()
            time.sleep(self.EVERY if self.status != "offline" else 1800)


UPDATER = Updater()

NET_FILE = os.path.join(DATA_DIR, "kos-net.json")
try:
    with open(NET_FILE, encoding="utf-8") as _f:
        NET = json.load(_f)
except (OSError, ValueError):
    NET = {}
LAN_OK = os.environ.get("KOS_BOOT") == "1"          # 只有 Windows 版（boot.py 啟動）能開手機連線；Mac 上用 Tailscale
LAN_ON = LAN_OK and bool(NET.get("lan")) and len(str(NET.get("key") or "")) >= 12


def lan_ip():
    """這台電腦在區網的位址（UDP connect 不會真的送封包，只是問系統走哪張網卡）"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        ip = ""
    finally:
        s.close()
    return "" if ip.startswith("127.") or ip.startswith("0.") else ip


def lan_info(local):
    ip = lan_ip() if LAN_ON else ""
    return {"available": LAN_OK, "local": local, "on": LAN_ON, "ip": ip,
            "url": "http://%s:%d/?k=%s" % (ip, PORT, NET["key"]) if (LAN_ON and ip and local) else ""}


# ── QR code（手機連線用）：位元組模式、錯誤更正 M、版本 1–9（最多約 180 字）。照 QR 規格自己寫，不用任何套件 ──
_QR_EC = {1: (10, [16]), 2: (16, [28]), 3: (26, [44]), 4: (18, [32, 32]), 5: (24, [43, 43]), 6: (16, [27] * 4),
          7: (18, [31] * 4), 8: (22, [38, 38, 39, 39]), 9: (22, [36, 36, 36, 37, 37])}
_QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46]}


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs(data, degree):
    div = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            div[j] = _gf_mul(div[j], root)
            if j + 1 < degree:
                div[j] ^= div[j + 1]
        root = _gf_mul(root, 2)
    res = [0] * degree
    for b in data:
        f = b ^ res.pop(0)
        res.append(0)
        for i in range(degree):
            res[i] ^= _gf_mul(div[i], f)
    return res


def qr_matrix(text):
    """回傳 [[bool]]（True＝黑），找不到放得下的版本丟 ValueError"""
    data = text.encode("utf-8")
    for ver in range(1, 10):
        ecl, blocks = _QR_EC[ver]
        cap = sum(blocks)
        if 4 + 8 + len(data) * 8 <= cap * 8:
            break
    else:
        raise ValueError("太長了")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(7, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < cap:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    chunks, k = [], 0
    for n in blocks:
        chunks.append(words[k:k + n])
        k += n
    eccs = [_rs(c, ecl) for c in chunks]
    final = []
    for i in range(max(blocks)):
        for c in chunks:
            if i < len(c):
                final.append(c[i])
    for i in range(ecl):
        for e in eccs:
            final.append(e[i])

    size = 17 + 4 * ver
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, v):
        mod[y][x] = v
        fn[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    al = _QR_ALIGN[ver]
    for i, ay in enumerate(al):
        for j, ax in enumerate(al):
            if (i == 0 and j == 0) or (i == 0 and j == len(al) - 1) or (i == len(al) - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(mask):
        d = (0 << 3) | mask                            # 錯誤更正 M 的格式碼是 00
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        b = ((d << 10) | rem) ^ 0x5412
        bit = lambda i: (b >> i) & 1 == 1
        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)

    draw_format(0)
    if ver >= 7:
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        b = (ver << 12) | rem
        for i in range(18):
            v = (b >> i) & 1 == 1
            a, c = size - 11 + i % 3, i // 3
            setf(a, c, v)
            setf(c, a, v)

    i = 0
    nbits = len(final) * 8
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = size - 1 - vert if ((right + 1) & 2) == 0 else vert
                if not fn[y][x] and i < nbits:
                    mod[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2

    masks = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0, lambda x, y: (x + y) % 3 == 0,
             lambda x, y: (x // 3 + y // 2) % 2 == 0, lambda x, y: x * y % 2 + x * y % 3 == 0,
             lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0, lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]

    def apply(m):
        for y in range(size):
            for x in range(size):
                if not fn[y][x] and masks[m](x, y):
                    mod[y][x] = not mod[y][x]

    def penalty():
        p = 0
        lines = [row for row in mod] + [[mod[y][x] for y in range(size)] for x in range(size)]
        for ln in lines:
            run = 1
            for k in range(1, size + 1):
                if k < size and ln[k] == ln[k - 1]:
                    run += 1
                else:
                    if run >= 5:
                        p += run - 2
                    run = 1
            s = "".join("1" if v else "0" for v in ln)
            p += 40 * (s.count("10111010000") + s.count("00001011101"))
        for y in range(size - 1):
            for x in range(size - 1):
                if mod[y][x] == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                    p += 3
        dark = sum(v for row in mod for v in row)
        p += abs(dark * 20 - size * size * 10) // (size * size) * 10
        return p

    best, best_p = 0, None
    for m in range(8):
        apply(m)
        draw_format(m)
        pt = penalty()
        if best_p is None or pt < best_p:
            best, best_p = m, pt
        apply(m)                                       # 再套一次＝還原
    apply(best)
    draw_format(best)
    return mod


def qr_svg(text):
    m = qr_matrix(text)
    n = len(m) + 8
    path = "".join("M%d %dh1v1h-1z" % (x + 4, y + 4) for y, row in enumerate(m) for x, v in enumerate(row) if v)
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" shape-rendering="crispEdges">'
            '<rect width="%d" height="%d" fill="#fff"/><path d="%s" fill="#000"/></svg>' % (n, n, n, n, path))


# ── 圖示：64×64 像素畫，照名稱的第一個字畫（Safari 網頁 App、Edge 視窗、分頁小圖示都用這個）──
# 上面一行小字 //OS、中間大字母（黃＋洋紅陰影）、下面看板的分格進度條。名稱第一個字不是英文／數字就畫 //。
# 不用任何影像套件（Windows 版的 Python 沒有），自己寫 PNG。
_G = """
A ..###.. .##.##. ##...## ##...## ####### ##...## ##...##
B ######. ##...## ##...## ######. ##...## ##...## ######.
C ..####. .##..## ##..... ##..... ##..... .##..## ..####.
D #####.. ##..##. ##...## ##...## ##...## ##..##. #####..
E ####### ##..... ##..... ######. ##..... ##..... #######
F ####### ##..... ##..... ######. ##..... ##..... ##.....
G ..##### .##.... ##..... ##..### ##...## .##..## ..#####
H ##...## ##...## ##...## ####### ##...## ##...## ##...##
I ######. ..##... ..##... ..##... ..##... ..##... ######.
J ....### .....## .....## .....## ##...## ##...## .#####.
K ##...## ##..##. ##.##.. ####... ##.##.. ##..##. ##...##
L ##..... ##..... ##..... ##..... ##..... ##..... #######
M ##...## ###.### ####### ####### ##.#.## ##...## ##...##
N ##...## ###..## ####.## ##.#### ##..### ##...## ##...##
O .#####. ##...## ##...## ##...## ##...## ##...## .#####.
P ######. ##...## ##...## ######. ##..... ##..... ##.....
Q .#####. ##...## ##...## ##...## ##.#### ##..##. .###.##
R ######. ##...## ##...## #####.. ##.###. ##..### ##...##
S .#####. ##...## ##..... .#####. .....## ##...## .#####.
T ######. ..##... ..##... ..##... ..##... ..##... ..##...
U ##...## ##...## ##...## ##...## ##...## ##...## .#####.
V ##...## ##...## ##...## ###.### .#####. ..###.. ...#...
W ##...## ##...## ##.#.## ####### ####### ###.### ##...##
X ##...## ###.### .#####. ..###.. .#####. ###.### ##...##
Y ##..##. ##..##. ##..##. .####.. ..##... ..##... ..##...
Z ####### ....### ...###. ..###.. .###... ###.... #######
0 .#####. ##...## ##..### ##.#.## ###..## ##...## .#####.
1 ..##... .###... ..##... ..##... ..##... ..##... ######.
2 .#####. ##...## ....### ..####. .###... ###.... #######
3 ####### ....##. ...##.. ..####. .....## ##...## .#####.
4 ...###. ..####. .##.##. ##..##. ####### ....##. ....##.
5 ######. ##..... ######. .....## .....## ##...## .#####.
6 ..####. .##.... ##..... ######. ##...## ##...## .#####.
7 ####### ##...## ....##. ...##.. ..##... ..##... ..##...
8 .#####. ##...## ##...## .#####. ##...## ##...## .#####.
9 .#####. ##...## ##...## .###### .....## ....##. .####..
/ .....## ....##. ...##.. ..##... .##.... ##..... ##.....
"""
GLYPHS = {ln[0]: ln[2:].split() for ln in _G.strip().splitlines()}
ICON_SIZES = {"icon.png": 64, "favicon.ico": 64, "apple-touch-icon.png": 512, "icon-512.png": 512, "app.ico": 256}   # app.ico：Windows 工作列／捷徑用（boot.py 抓）
_ICON_CACHE = {}


def icon_letter(brand):
    c = (str(brand or "").strip() or "LIFE")[0].upper()
    return c if c in GLYPHS and c != "/" else "/"


def icon_pixels(letter):
    """回傳 64×64 的 [[(r,g,b)]]"""
    n, bg0, bg1, grid = 64, (22, 19, 43), (7, 6, 13), (44, 39, 86)
    cyan, mag, yel = (0, 240, 255), (255, 42, 109), (252, 238, 10)
    px = []
    for y in range(n):
        t = y / (n - 1)
        base = tuple(round(bg0[k] * (1 - t) + bg1[k] * t) for k in range(3))
        line = tuple(round(base[k] * 0.78 + grid[k] * 0.22) for k in range(3))
        px.append([line if (x % 8 == 4 or y % 8 == 4) else base for x in range(n)])

    def put(x, y, w, h, c):
        for j in range(max(0, y), min(n, y + h)):
            for i in range(max(0, x), min(n, x + w)):
                px[j][i] = c

    def glyph(ch, x, y, s, c, shadow=None, off=1):
        for col, d in ((shadow, off), (c, 0)):
            if col:
                for j, row in enumerate(GLYPHS[ch]):
                    for i, v in enumerate(row):
                        if v == "#":
                            put(x + i * s + d, y + j * s + d, s, s, col)

    for k, ch in enumerate("//OS"):                    # 上面一行小字
        glyph(ch, 17 + k * 8, 8, 1, cyan)
    if letter == "/":
        glyph("/", 9, 21, 3, yel, mag, 2)
        glyph("/", 31, 21, 3, yel, mag, 2)
    else:
        glyph(letter, 17, 19, 4, yel, mag, 2)
    for i in range(8):                                 # 分格進度條：亮 5 格
        put(12 + i * 5, 52, 4, 3, yel if i < 5 else grid)
    return px


def png_bytes(px, scale, alpha=False):
    import struct
    import zlib
    raw = bytearray()
    for row in px:
        line = b"\x00" + b"".join((bytes(c) + b"\xff" if alpha else bytes(c)) * scale for c in row)
        raw += line * scale
    w = len(px[0]) * scale

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, w, 8, 6 if alpha else 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def icon_png(letter, size):
    key = (letter, size)
    if key not in _ICON_CACHE:
        _ICON_CACHE[key] = png_bytes(icon_pixels(letter), max(1, size // 64))
    return _ICON_CACHE[key]


def icon_ico(letter):
    """Windows 的 .ico：256／128／64 三種大小（PNG 格式、RGBA），小的讓 Windows 自己縮"""
    import struct
    key = (letter, "ico")
    if key not in _ICON_CACHE:
        px = icon_pixels(letter)
        imgs = [(n, png_bytes(px, n // 64, alpha=True)) for n in (256, 128, 64)]
        out, off = struct.pack("<HHH", 0, 1, len(imgs)), 6 + 16 * len(imgs)
        for n, d in imgs:
            out += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(d), off)
            off += len(d)
        _ICON_CACHE[key] = out + b"".join(d for _, d in imgs)
    return _ICON_CACHE[key]


CODE_FILES = ("index.html", "app.js", "style.css")


def code_ver():
    """程式版本：三個程式檔的修改時間＋大小。部署新版它就變，前端看到變了會自己重新載入。"""
    parts = []
    for n in CODE_FILES:
        try:
            st = os.stat(os.path.join(ROOT, n))
            parts.append("%x-%x" % (st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append("-")
    return hashlib.md5("|".join(parts).encode()).hexdigest()[:10]


def sound_name(n):
    """音檔檔名清乾淨：只能是單純的檔名（不能有路徑）、副檔名要是音檔、不能是隱藏檔；不合格回 None"""
    n = unicodedata.normalize("NFC", str(n or "")).strip()
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", n).strip(" .")
    if not n or len(n) > 80 or os.path.splitext(n)[1].lower() not in AUDIO_EXT or not os.path.splitext(n)[0].strip():
        return None
    return n


def sound_taken(n, but=None):
    """sounds/ 裡有沒有同名的（不分大小寫：Windows、Mac 的檔案系統都不分）"""
    if not os.path.isdir(SOUNDS):
        return False
    low = n.lower()
    return any(x.lower() == low and x != but for x in os.listdir(SOUNDS))


def sound_list():
    out = []
    if os.path.isdir(SOUNDS):
        for n in sorted(os.listdir(SOUNDS)):
            p = os.path.join(SOUNDS, n)
            if n.startswith(".") or not n.lower().endswith(AUDIO_EXT) or not os.path.isfile(p):
                continue
            st = os.stat(p)
            out.append({"n": unicodedata.normalize("NFC", n), "v": "%x%x" % (st.st_mtime_ns // 1000000, st.st_size)})
    return out


def write_data(state):
    """存 data.json（呼叫的人要拿著 LOCK）：每天第一次先備份、版本號 +1。手機／電腦存檔和工地看板連動都走這裡"""
    current = read_state()
    cur = meta(current)
    UPDATER.last_write = time.time()
    if current is not None:
        os.makedirs(BACKUPS, exist_ok=True)
        backup = os.path.join(BACKUPS, "data-%s.json" % datetime.date.today().strftime("%Y%m%d"))
        if not os.path.exists(backup):
            shutil.copy2(DATA, backup)
            old = sorted(n for n in os.listdir(BACKUPS) if n.startswith("data-") and n.endswith(".json"))
            for name in old[:-KEEP_BACKUPS]:
                os.remove(os.path.join(BACKUPS, name))
    state["_rev"] = cur["rev"] + 1
    state["_savedAt"] = datetime.datetime.now().isoformat(timespec="seconds")
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = DATA + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    replace_file(tmp, DATA)
    return state


# ---------- 工地看板連動（11/29，389 看板） ----------
# 設定在 data.json 的 ext＝{name, url}（齒輪 → 工地看板），沒填就不跑。每 30 秒（手機／電腦存檔後馬上）：
#   389 的 01 今日／02 明日／03 追蹤 ⇄ 每日任務：任務帶 xid＝389 項目 id；現場 → 名稱有「現場」的類別、內務 → 有「內務」的類別；
#   今日＝排今天、明日＝排明天、追蹤＝沒日期。日期雙向（11/29）：Life 改成今天／明天 → 389 搬到今日／明日，改成別天或清掉 → 搬到追蹤、
#   Life 留著那個日期；追蹤裡排了日期的，到了那天自動搬到今日；389 搬區 → Life 日期跟著變。上次對好的日期記在 link389.json 的 d。
#   打勾、改名、換類別兩邊都同步；389 刪掉（或搬到工班欄）→ 沒做完的刪、做完的留著只斷開；Life 刪掉 → 389 也刪。
#   上次對好的樣子記在 link389.json：比對它才知道是哪一邊改的（兩邊都改同一項時 389 贏）。389 連不到就整輪跳過，下一輪再對。
LINK_FILE = os.path.join(DATA_DIR, "link389.json")


class Link:
    def __init__(self):
        self.wake = threading.Event()
        self.st = {"on": False, "ok": None, "at": 0, "err": "", "n": 0}

    @staticmethod
    def _call(url, body=None):
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json", "X-YM": "1", "User-Agent": "LifeOS-Link"})
        with urllib.request.urlopen(req, timeout=15, context=Updater._ctx() if url.startswith("https") else None) as r:
            return json.loads(r.read(4 * 1024 * 1024))

    @staticmethod
    def _uid():
        n, digits, b = int(time.time() * 1000), "0123456789abcdefghijklmnopqrstuvwxyz", ""
        while n:
            n, r = divmod(n, 36)
            b = digits[r] + b
        return "t" + b + "".join(secrets.choice(digits) for _ in range(3))   # 跟畫面的 uid('t') 同一種（逾期扣款靠它算建立日）

    def once(self):
        try:
            state = read_state() or {}
        except ValueError:
            return 300
        cfg = state.get("ext") if isinstance(state.get("ext"), dict) else {}
        url = str(cfg.get("url") or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            self.st.update(on=False, ok=None, err="")
            return 300
        self.st["on"] = True
        R = {i["id"]: i for i in self._call(url + "/api/link").get("items", []) if isinstance(i, dict) and i.get("id")}
        try:
            with open(LINK_FILE, encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, ValueError):
            snap = {}
        same = snap.get("url") == url                     # 換了別的看板：舊的對照不算數，也不在新看板重建
        S = snap.get("items", {}) if same else {}
        today = datetime.date.today()
        day = {"today": today.isoformat(), "tomorrow": (today + datetime.timedelta(days=1)).isoformat(), "follow": ""}
        ops, nolink = [], set()
        with LOCK:
            life = read_state()
            if not life or not isinstance(life.get("tasks"), list):
                return 300
            tasks = life["tasks"]
            T = {t["xid"]: t for t in tasks if t.get("xid")}
            cats = life.get("cats") or []
            c_site = next((c["id"] for c in cats if "現場" in str(c.get("name"))), "")
            c_off = next((c["id"] for c in cats if "內務" in str(c.get("name"))), "")
            kcat = lambda k: c_off if k == "office" else c_site
            catk = lambda c: "office" if c and c == c_off else "site" if c and c == c_site else None
            done = lambda t: t.get("status") == "完成"
            changed = False

            def set_done(t, d):
                nonlocal changed
                if d == done(t):
                    return
                if d:
                    t["status"], t["doneAt"] = "完成", int(time.time() * 1000)
                else:
                    t["status"] = "未開始"
                    t.pop("doneAt", None)
                changed = True

            def put(t, k, v):
                nonlocal changed
                if t.get(k) != v:
                    t[k], changed = v, True

            for i in set(R) | set(S) | set(T):
                r, s, t = R.get(i), S.get(i), T.get(i)
                if s and s.get("nolink"):
                    s = None
                if r and not t:
                    if s:                                  # 連過、Life 這邊刪掉了 → 389 也刪
                        ops.append({"op": "del", "id": i})
                    elif r.get("done"):                    # 389 已經勾掉的不帶進來
                        nolink.add(i)
                    else:
                        tasks.append({"id": self._uid(), "p": "", "type": "行動", "status": "未開始", "name": r["text"], "sched": day.get(r["sec"], ""),
                                      "est": "", "wait": "", "cat": kcat(r.get("k")), "xid": i})
                        changed = True
                    continue
                if r and t:
                    up = {}
                    if s is None:                          # 第一次配對：名稱用 389 的；有一邊勾了就算完成；類別以 Life 的為準
                        d = bool(r.get("done")) or done(t)
                        set_done(t, d)
                        if d != bool(r.get("done")):
                            up["done"] = d
                        put(t, "name", r["text"])
                        lk = catk(t.get("cat"))
                        if lk and lk != r.get("k"):
                            up["k"] = lk
                        elif not lk:
                            put(t, "cat", kcat(r.get("k")))
                    else:
                        if bool(r.get("done")) != bool(s.get("done")):
                            set_done(t, bool(r.get("done")))
                        elif done(t) != bool(s.get("done")):
                            up["done"] = done(t)
                        name = str(t.get("name") or "").strip()
                        if r["text"] != s.get("text"):
                            put(t, "name", r["text"])
                        elif name and name != s.get("text"):
                            up["text"] = name
                        lk = catk(t.get("cat"))
                        if r.get("k") != s.get("k"):
                            put(t, "cat", kcat(r.get("k")))
                        elif lk and lk != s.get("k"):
                            up["k"] = lk
                    want, cur = day.get(r["sec"], ""), t.get("sched") or ""
                    if s is None:                          # 第一次配對：今日／明日照區，追蹤保留 Life 的日期
                        if r["sec"] != "follow":
                            put(t, "sched", want)
                    elif r["sec"] != s.get("sec"):         # 389 搬了區 → Life 日期跟著（搬到追蹤＝清掉日期）
                        put(t, "sched", want)
                    elif cur != s.get("d", cur):           # Life 改了日期 → 389 搬到對應的區（過去的日期當作今天）
                        if cur and cur < day["today"]:
                            cur = day["today"]
                            put(t, "sched", cur)
                        to = "today" if cur == day["today"] else "tomorrow" if cur == day["tomorrow"] else "follow"
                        if to != r["sec"]:
                            up["sec"] = to
                    elif done(t):                          # 做完的不換日期，留在完成那天（12/03：不然 389 留著不清，Life 今日就一直有）
                        pass
                    elif r["sec"] != "follow":             # 沒人動：今日／明日每天換成當天的日期（今日沒做完的不會變逾期）
                        put(t, "sched", want)
                    elif cur and cur <= day["today"]:      # 追蹤裡排了日期、到了那天 → 搬到今日
                        put(t, "sched", day["today"])
                        up["sec"] = "today"
                    if up:
                        ops.append(dict(op="set", id=i, **up))
                    continue
                if t:                                      # 389 沒有這一項了
                    if s:                                  # 389 刪掉或搬到工班欄 → Life 也刪（12/03 使用者：「我都刪掉了為何還在」）
                        if done(t):                        # 做完拿到的錢留著：入帳紀錄拿掉 ref，畫面的 settle 就不會當成「24 小時內刪掉」收回
                            for e in (life.get("wallet") or {}).get("log") or []:
                                if e.get("ref") == "t:" + t["id"]:
                                    e.pop("ref", None)
                                    e["fix"] = 1           # 錢包明細不出現刪除鈕（沒 ref 的會被當成花費）
                        tasks.remove(t)
                        changed = True
                    elif same:                             # 復原了刪掉的任務：在 389 重建
                        sec = "today" if t.get("sched") == day["today"] else "tomorrow" if t.get("sched") == day["tomorrow"] else "follow"
                        ops.append({"op": "add", "ref": t["id"], "sec": sec, "text": t.get("name") or "（未命名）", "k": catk(t.get("cat")) or "site", "done": done(t)})
                    else:                                  # 第一次連這個看板：對不到的只斷開
                        t.pop("xid", None)
                        changed = True
            if changed:
                life["_by"] = "工地看板"
                write_data(life)
            dmap = {t["xid"]: t.get("sched") or "" for t in tasks if t.get("xid")}   # 這一輪對好的日期
            dref = {t["id"]: t.get("sched") or "" for t in tasks}
        items = list(R.values())
        if ops:
            res = self._call(url + "/api/link", {"ops": ops})
            items = res.get("items", [])
            ids = res.get("ids") or {}
            if ids:
                with LOCK:
                    life = read_state()
                    hit = False
                    for t in life.get("tasks", []):
                        if t.get("id") in ids:
                            t["xid"], hit = ids[t["id"]], True
                            dmap[ids[t["id"]]] = dref.get(t["id"], "")
                    if hit:
                        life["_by"] = "工地看板"
                        write_data(life)
        keep = {i["id"]: {"text": i["text"], "done": bool(i.get("done")), "sec": i.get("sec"), "k": i.get("k"), "d": dmap.get(i["id"], "")} for i in items if i.get("id")}
        for i in nolink | {k for k, v in S.items() if v.get("nolink")}:
            if i in keep and keep[i]["done"]:
                keep[i]["nolink"] = True
        tmp = LINK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"url": url, "at": int(time.time()), "items": keep}, f, ensure_ascii=False)
        replace_file(tmp, LINK_FILE)
        self.st.update(ok=True, at=int(time.time()), err="", n=sum(1 for v in keep.values() if not v.get("nolink")))
        return 30

    def loop(self):
        while True:
            try:
                wait = self.once()
            except Exception as e:                         # noqa: BLE001  389 沒開、網路斷了：下一輪再試
                self.st.update(ok=False, at=int(time.time()), err=("%s: %s" % (type(e).__name__, e))[:200])
                wait = 60
            self.wake.wait(wait)
            self.wake.clear()


LINK = Link()


# ---------- 帳本：真實的錢（12/14，記帳本 app 匯入） ----------
# 跟 data.json 分開放 ledger.json：點數錢包、多裝置同步、localStorage 都不碰它；打開錢包的「帳本」分頁才載入。
# 匯入：記帳本「設置 → 導出」的 xlsx（com.budget.portable-xlsx），用內建 zipfile 讀，不用裝套件。
#   每筆都有記帳本的編號（source_uid）：重新匯入同一份或新一份不會重複。在 Life 改過的（ed）以 Life 為準、
#   在 Life 刪掉的記在 del 不會再出現、在 Life 新增的（own）不會被匯入蓋掉；記帳本刪掉的（新匯出沒有、又沒在 Life 改過）就拿掉。
# 修改：POST /api/ledger/ops {ops: [...]}，一筆一筆套用（put／del 紀錄、rule 開關、rule_put／rule_del 固定支出、
#   sub_del／sub_put 訂閱、lput／ldel 其他清單〔LED_EDIT〕、cat_rename 分類改名、adj 帳戶校正、budget 預算〔per q＝每季〕）。
# 重複記帳（rules，記帳本的 booking_id）：GET 時把到期的補上，編號 rp:<規則>:<年月> 固定，兩台同時打開也不會重複。
LEDGER = os.path.join(DATA_DIR, "ledger.json")
LED_LISTS = ("books", "accts", "cats", "recs", "xfer", "subs", "subRecs", "loans", "loanRecs", "savings", "savRecs")
LED_EDIT = ("books", "accts", "cats", "xfer", "subs", "loans", "loanRecs", "savings", "savRecs")   # lput／ldel 能改的清單（紀錄走 put／del）
X_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
X_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def xlsx_sheets(data):
    """xlsx → {工作表名稱: [[儲存格值…]…]}（只用標準函式庫；字串、數字、布林）"""
    z = zipfile.ZipFile(io.BytesIO(data))
    if sum(i.file_size for i in z.infolist()) > 300 * 1024 * 1024:
        raise ValueError("檔案解開太大")
    import xml.etree.ElementTree as ET
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(X_NS + "si"):
            shared.append("".join(t.text or "" for t in si.iter(X_NS + "t")))

    def col(ref):
        n = 0
        for ch in ref:
            if not ch.isalpha():
                break
            n = n * 26 + ord(ch.upper()) - 64
        return n - 1

    out = {}
    for s in wb.iter(X_NS + "sheet"):
        target = rels.get(s.get(X_REL)) or ""
        path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        rows = []
        for row in ET.fromstring(z.read(path)).iter(X_NS + "row"):
            vals = []
            for c in row.findall(X_NS + "c"):
                i = col(c.get("r") or "")
                t, v = c.get("t"), c.find(X_NS + "v")
                if t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(X_NS + "t"))
                elif v is None or v.text is None:
                    val = None
                elif t == "s":
                    val = shared[int(v.text)]
                elif t == "b":
                    val = v.text == "1"
                elif t in ("str", "e"):
                    val = v.text
                else:
                    f = float(v.text)
                    val = int(f) if f.is_integer() and abs(f) < 1e15 else f
                while len(vals) < i:
                    vals.append(None)
                if i >= 0:
                    vals.append(val) if len(vals) == i else vals.__setitem__(i, val)
            rows.append(vals)
        out[s.get("name")] = rows
    return out


def _ms(iso):
    """2026-03-13T07:02:59.080Z → 毫秒"""
    if not iso:
        return None
    try:
        return int(datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _num(x):
    try:
        f = float(x or 0)
    except (TypeError, ValueError):
        return 0
    f = round(f, 4)
    return int(f) if f.is_integer() else f


def _clean(d):
    return {k: v for k, v in d.items() if v not in (None, "", [], False)}


def ledger_from_xlsx(data):
    """記帳本的匯出檔 → 帳本格式（卡號、記錄人、照片不收）"""
    sh = xlsx_sheets(data)

    def table(name):
        rows = sh.get(name) or []
        if not rows:
            return []
        head = [str(h or "") for h in rows[0]]
        return [dict(zip(head, r + [None] * (len(head) - len(r)))) for r in rows[1:] if any(x is not None for x in r)]

    man = {r.get("key"): r.get("value") for r in table("_Manifest")}
    if man.get("format_id") != "com.budget.portable-xlsx" or "Records" not in sh:
        raise ValueError("這不是記帳本「導出」的檔案")
    out = {"src": _clean({"exported": man.get("exported_at_utc"), "app": man.get("app_version"), "tz": man.get("timezone")})}
    out["books"] = [_clean({"id": r["source_uid"], "name": r["name"], "ord": _num(r.get("sort_order")), "st": r.get("status") or 0}) for r in table("Ledgers")]
    rec_cur = {}
    for r in table("Records"):
        rec_cur.setdefault(r.get("ledger_id"), {}).setdefault(r.get("original_currency") or "TWD", 0)
        rec_cur[r.get("ledger_id")][r.get("original_currency") or "TWD"] += 1
    for b in out["books"]:
        c = rec_cur.get(b["id"]) or {}
        b["cur"] = max(c, key=c.get) if c else "TWD"
    out["accts"] = [_clean({
        "id": r["source_uid"], "name": r["name"], "cur": r.get("currency") or "TWD", "credit": r.get("account_type") == 0,
        "limit": _num(r.get("credit_limit")) if r.get("account_type") == 0 else None,
        "init": _num(r.get("credit_limit")) if r.get("account_type") != 0 else None,
        "stmt": r.get("statement_day"), "bill": r.get("bill_day"), "st": r.get("status") or 0,
        "out": not r.get("in_assets"), "ord": _num(r.get("sort_order"))}) for r in table("Accounts")]
    subs = {}
    for s in table("Subcategories"):
        subs.setdefault(s.get("category_id"), []).append((_num(s.get("sort_order")), s.get("name")))
    out["cats"] = [_clean({
        "id": r["source_uid"], "book": r.get("ledger_id"), "name": r.get("name"), "inc": bool(r.get("is_income")),
        "ord": _num(r.get("sort_order")), "subs": [n for _, n in sorted(subs.get(r["source_uid"], []), key=lambda x: -x[0]) if n]})
        for r in table("Categories") if (r.get("status") or 0) != -1]
    labels = {}
    for l in table("RecordLabels"):
        labels.setdefault(l.get("record_id"), []).append(l.get("label"))
    kind = {"expense": "e", "income": "i", "reimbursement": "r", "refund": "f"}
    out["recs"] = [_clean({
        "id": r["source_uid"], "b": r.get("ledger_id"), "c": r.get("category_name"), "s": r.get("subcategory_name"),
        "a": r.get("account_id"), "cur": r.get("original_currency") or "TWD", "amt": _num(r.get("original_amount")),
        "aamt": _num(r.get("account_amount")) if r.get("account_currency") and r.get("account_currency") != r.get("original_currency") else None,
        "t": _ms(r.get("occurred_at_utc")), "n": r.get("note"), "k": kind.get(r.get("record_type"), "e"),
        "tg": labels.get(r["source_uid"]), "ig": 1 if r.get("ignore") else None, "p": r.get("parent_record_id"), "rp": r.get("booking_id")})
        for r in table("Records")]
    xk = {"transfer": "t", "fee": "fee", "balance_adjustment": "adj"}
    out["xfer"] = [_clean({
        "id": r["source_uid"], "a": r.get("account_id"), "ca": r.get("counterpart_account_id"), "cp": r.get("counterpart_entry_id"),
        "cur": r.get("original_currency") or "TWD", "amt": _num(r.get("original_amount")) * (1 if r.get("is_income") else -1),
        "t": _ms(r.get("occurred_at_utc")), "n": r.get("note"), "k": xk.get(r.get("entry_type"), "t")}) for r in table("AccountTransactions")]
    per = {1: "月", 2: "年", 3: "週", 4: "日"}
    out["subs"] = [_clean({
        "id": r["source_uid"], "name": r.get("name"), "b": r.get("ledger_id"), "a": r.get("account_id"), "cur": r.get("currency") or "TWD",
        "amt": _num(r.get("amount")), "per": r.get("重復週期") or per.get(r.get("period"), ""), "t": _ms(r.get("payment_date_utc")),
        "end": _ms(r.get("end_date_utc")), "st": r.get("status") or 0}) for r in table("SubscriptionModels")]
    out["subRecs"] = [_clean({"id": r["source_uid"], "sub": r.get("subscription_id"), "a": r.get("account_id"), "cur": r.get("currency") or "TWD",
                              "amt": _num(r.get("amount")), "t": _ms(r.get("occurred_at_utc")), "n": r.get("note")}) for r in table("SubscriptionRecords")]
    out["loans"] = [_clean({
        "id": r["source_uid"], "in": r.get("loan_type") == 1, "who": r.get("target") or r.get("nick_name"), "amt": _num(r.get("amount")),
        "cur": r.get("currency") or "TWD", "t": _ms(r.get("loan_date_utc")), "end": _ms(r.get("end_date_utc")), "a": r.get("account_id"),
        "n": r.get("note"), "st": r.get("status") or 0}) for r in table("Loans")]
    out["loanRecs"] = [_clean({"id": r["source_uid"], "loan": r.get("loan_id"), "more": r.get("loan_type") == 1, "amt": _num(r.get("amount")),
                               "cur": r.get("currency") or "TWD", "a": r.get("account_id"), "t": _ms(r.get("occurred_at_utc")), "n": r.get("note")})
                       for r in table("LoanRecords")]
    out["savings"] = [_clean({"id": r["source_uid"], "name": r.get("name"), "cur": r.get("currency") or "TWD", "base": _num(r.get("base_value")),
                              "goal": _num(r.get("target_value")), "ord": _num(r.get("sort_order"))}) for r in table("Savings")]
    out["savRecs"] = [_clean({"id": r["source_uid"], "sav": r.get("saving_id"), "amt": _num(r.get("value")) * (-1 if r.get("收支") == "取出" else 1),
                              "t": _ms(r.get("occurred_at_utc")), "n": r.get("note")}) for r in table("SavingRecords")]
    for k in LED_LISTS:
        out[k] = [x for x in out.get(k, []) if x.get("id")]
    return out


def read_ledger():
    with LOCK:
        if not os.path.exists(LEDGER):
            return None
        with open(LEDGER, "r", encoding="utf-8") as f:
            return json.load(f)


def write_ledger(led):
    """存 ledger.json（呼叫的人要拿著 LOCK）：每天第一次先備份到 backups/ledger-日期.json，版本號 +1"""
    if os.path.exists(LEDGER):
        os.makedirs(BACKUPS, exist_ok=True)
        backup = os.path.join(BACKUPS, "ledger-%s.json" % datetime.date.today().strftime("%Y%m%d"))
        if not os.path.exists(backup):
            shutil.copy2(LEDGER, backup)
            old = sorted(n for n in os.listdir(BACKUPS) if n.startswith("ledger-") and n.endswith(".json"))
            for name in old[:-KEEP_BACKUPS]:
                os.remove(os.path.join(BACKUPS, name))
    led["rev"] = int(led.get("rev") or 0) + 1
    led["savedAt"] = datetime.datetime.now().isoformat(timespec="seconds")
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(led, f, ensure_ascii=False, separators=(",", ":"))
    replace_file(tmp, LEDGER)
    return led


def _ym(ms):
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m")


def ledger_rules(led):
    """從匯入的紀錄整理重複記帳規則：同一個 booking_id 取最新一筆；最近 62 天內還有出現的才算還在跑"""
    rules = {r["id"]: r for r in led.get("rules") or []}
    dead = set(led.get("del") or [])                   # 在 Life 刪掉的規則不再從紀錄長回來
    last = {}
    for r in led["recs"]:
        if r.get("rp") and r["rp"] not in dead and not str(r["id"]).startswith("rp:") and r.get("t"):
            if r["rp"] not in last or r["t"] > last[r["rp"]]["t"]:
                last[r["rp"]] = r
    now = time.time() * 1000
    for bid, r in last.items():
        d = datetime.datetime.fromtimestamp(r["t"] / 1000)
        base = {"b": r.get("b"), "c": r.get("c"), "s": r.get("s"), "a": r.get("a"), "cur": r.get("cur"), "amt": r.get("amt"),
                "k": r.get("k", "e"), "n": r.get("n"), "day": d.day, "hm": d.strftime("%H:%M")}
        old = rules.get(bid)
        if old and old.get("ed"):
            old["last"] = max(old.get("last") or "", _ym(r["t"]))
            continue
        rules[bid] = _clean(dict(base, id=bid, last=max((old or {}).get("last") or "", _ym(r["t"])),
                                 on=old.get("on", 1) if old else (1 if now - r["t"] < 62 * 864e5 else 0)))
        rules[bid]["on"] = rules[bid].get("on", 0)
    led["rules"] = list(rules.values())


def ledger_due(led):
    """把到期的重複記帳補成紀錄（今天以前、上次之後的每個月）；有補回傳 True"""
    today = datetime.date.today()
    ids = {r["id"] for r in led["recs"]}
    have = {(r.get("rp"), _ym(r["t"])) for r in led["recs"] if r.get("rp") and r.get("t")}   # 這個月已經有了（記帳本先記了）就不補
    dead = set(led.get("del") or [])
    changed = False
    for rule in led.get("rules") or []:
        if not rule.get("on"):
            continue
        y, m = map(int, (rule.get("last") or today.strftime("%Y-%m")).split("-"))
        while True:
            m += 1
            if m > 12:
                y, m = y + 1, 1
            if (y, m) > (today.year, today.month):
                break
            import calendar
            day = min(int(rule.get("day") or 1), calendar.monthrange(y, m)[1])
            if datetime.date(y, m, day) > today:
                break
            ym = "%04d-%02d" % (y, m)
            rid = "rp:%s:%s" % (rule["id"], ym)
            hh, mm = map(int, (rule.get("hm") or "09:00").split(":"))
            if rid not in ids and rid not in dead and (rule["id"], ym) not in have:
                led["recs"].append(_clean({"id": rid, "b": rule.get("b"), "c": rule.get("c"), "s": rule.get("s"), "a": rule.get("a"),
                                           "cur": rule.get("cur"), "amt": rule.get("amt"), "k": rule.get("k", "e"), "n": rule.get("n"),
                                           "rp": rule["id"], "own": 1,
                                           "t": int(datetime.datetime(y, m, day, hh, mm).timestamp() * 1000)}))
                ids.add(rid)
            rule["last"] = ym
            changed = True
    return changed


def ledger_merge(old, new):
    """匯入：記帳本的新資料併進現有帳本（規則見上面）"""
    old = old or {}
    dead = set(old.get("del") or [])
    out = {k: v for k, v in old.items() if k not in LED_LISTS}
    out["src"] = new.get("src")
    stat = {"add": 0, "upd": 0, "gone": 0, "keep": 0}
    imported_rp = {(r.get("rp"), _ym(r["t"])) for r in new.get("recs", []) if r.get("rp") and r.get("t")}
    for k in LED_LISTS:
        cur = {x["id"]: x for x in old.get(k) or []}
        res = []
        seen = set()
        for x in new.get(k) or []:
            if x["id"] in dead:
                continue
            seen.add(x["id"])
            o = cur.get(x["id"])
            if o and o.get("ed"):
                res.append(o)
                stat["keep"] += k == "recs"
            else:
                res.append(x)
                if k == "recs" and o is None:
                    stat["add"] += 1
                elif k == "recs" and o != x:
                    stat["upd"] += 1
        for i, o in cur.items():
            if i in seen:
                continue
            if o.get("own"):
                if k == "recs" and str(i).startswith("rp:") and (o.get("rp"), _ym(o["t"])) in imported_rp:
                    continue                           # Life 自己補的重複記帳，記帳本也有同月那筆：留記帳本的
                res.append(o)
            elif o.get("ed"):
                res.append(o)
            elif k == "recs":
                stat["gone"] += 1
        out[k] = res
    ledger_rules(out)
    stat["recs"] = len(out["recs"])
    return out, stat


def ledger_ops(led, ops):
    """Life 裡的修改：一筆一筆套用，同一筆重送也一樣（離線排隊重送不會重複）"""
    led.setdefault("del", [])
    for op in ops if isinstance(ops, list) else []:
        if not isinstance(op, dict):
            continue
        kind = op.get("op")
        if kind == "put" and isinstance(op.get("item"), dict) and op["item"].get("id"):
            item = {k: v for k, v in op["item"].items() if not str(k).startswith("_")}
            i = next((n for n, r in enumerate(led["recs"]) if r["id"] == item["id"]), None)
            if i is None:
                if item["id"] in led["del"]:           # 復原刪掉的匯入紀錄：當成在 Life 改過的
                    led["del"].remove(item["id"])
                    item["ed"] = 1
                    item.pop("own", None)
                else:
                    item["own"] = 1
                led["recs"].append(item)
            else:
                if led["recs"][i].get("own"):
                    item["own"] = 1
                else:
                    item["ed"] = 1
                    item.pop("own", None)
                led["recs"][i] = item
        elif kind == "del" and op.get("id"):
            rid = op["id"]
            gone = [r for r in led["recs"] if r["id"] == rid]
            led["recs"] = [r for r in led["recs"] if r["id"] != rid]
            if (gone and not gone[0].get("own")) or str(rid).startswith("rp:"):
                if rid not in led["del"]:
                    led["del"].append(rid)
        elif kind == "rule" and op.get("id"):
            for r in led.get("rules") or []:
                if r["id"] == op["id"]:
                    r["on"] = 1 if op.get("on") else 0
                    if r["on"]:
                        r["last"] = max(r.get("last") or "", datetime.date.today().strftime("%Y-%m"))   # 重新打開：從下個月開始補
        elif kind == "adj" and op.get("id"):
            for a in led.get("accts") or []:
                if a["id"] == op["id"]:
                    a["adj"] = _num(op.get("adj"))
                    a["ed"] = 1
        elif kind == "lput" and op.get("list") in LED_EDIT and isinstance(op.get("item"), dict) and op["item"].get("id"):
            lst = led.setdefault(op["list"], [])
            item = {k: v for k, v in op["item"].items() if not str(k).startswith("_") and k not in ("own", "ed")}
            if item["id"] in led["del"]:
                led["del"].remove(item["id"])
            i = next((n for n, x in enumerate(lst) if x["id"] == item["id"]), None)
            if i is None:
                lst.append(dict(item, own=1, ed=1))
            else:
                lst[i] = dict(item, ed=1, **({"own": 1} if lst[i].get("own") else {}))   # 整筆換掉（清空的欄位才清得掉）
        elif kind == "ldel" and op.get("list") in LED_EDIT and op.get("id"):
            led[op["list"]] = [x for x in led.get(op["list"]) or [] if x["id"] != op["id"]]
            if op["id"] not in led["del"]:
                led["del"].append(op["id"])
        elif kind == "cat_rename" and op.get("book") and op.get("to") and op.get("from") != op.get("to"):
            a, b = str(op.get("from") or ""), str(op["to"])     # 分類改名：紀錄、固定支出、預算跟著改
            for r in led["recs"]:
                if r.get("b") == op["book"] and (r.get("c") or "") == a:
                    r["c"] = b
                    if not r.get("own"):
                        r["ed"] = 1
            for r in led.get("rules") or []:
                if r.get("b") == op["book"] and (r.get("c") or "") == a:
                    r["c"] = b
                    r["ed"] = 1
            cats = ((led.get("budgets") or {}).get(op["book"]) or {}).get("cats") or {}
            if a in cats:
                cats[b] = cats.pop(a)
        elif kind == "rule_put" and isinstance(op.get("item"), dict) and op["item"].get("id"):
            keys = ("id", "b", "c", "s", "a", "cur", "amt", "k", "n", "day", "hm", "on", "last")
            item = {k: op["item"][k] for k in keys if k in op["item"]}
            rules = led.setdefault("rules", [])
            i = next((n for n, r in enumerate(rules) if r["id"] == item["id"]), None)
            if item["id"] in led["del"]:
                led["del"].remove(item["id"])
            if i is None:
                item.setdefault("last", datetime.date.today().strftime("%Y-%m"))
                rules.append(dict(item, ed=1, own=1))
            else:
                rules[i] = dict(rules[i], **item, ed=1)     # 改過的規則：之後匯入不會被記帳本蓋掉
        elif kind == "rule_del" and op.get("id"):
            led["rules"] = [r for r in led.get("rules") or [] if r["id"] != op["id"]]
            if op["id"] not in led["del"]:
                led["del"].append(op["id"])
        elif kind == "sub_del" and op.get("id"):
            led["subs"] = [x for x in led.get("subs") or [] if x["id"] != op["id"]]
            if op["id"] not in led["del"]:
                led["del"].append(op["id"])
        elif kind == "sub_put" and isinstance(op.get("item"), dict) and op["item"].get("id"):
            item = {k: v for k, v in op["item"].items() if not str(k).startswith("_")}
            if item["id"] in led["del"]:
                led["del"].remove(item["id"])
            led["subs"] = [x for x in led.get("subs") or [] if x["id"] != item["id"]] + [dict(item, ed=1)]
        elif kind == "budget" and op.get("book"):
            b = led.setdefault("budgets", {})
            total = _num(op.get("total"))
            cats = {str(k): _num(v) for k, v in (op.get("cats") or {}).items() if _num(v) > 0}
            if total > 0 or cats:
                b[str(op["book"])] = _clean({"total": total, "cats": cats, "per": "q" if op.get("per") == "q" else None})   # per q＝每季
            else:
                b.pop(str(op["book"]), None)
    return led


def meta(state):
    state = state or {}
    return {"rev": int(state.get("_rev") or 0), "savedAt": state.get("_savedAt") or "", "by": state.get("_by") or ""}


class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"                  # 連線重複用，不用每個請求重新握手
    timeout = 75                                   # 閒置的連線自己斷，不佔著執行緒

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def log_message(self, fmt, *args):  # 只記錄寫入與錯誤
        if self.command != "GET" or (len(args) > 1 and str(args[1]) >= "400"):
            super().log_message(fmt, *args)

    def _local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _gate(self):
        """手機連線的鑰匙：本機（含 Tailscale Serve 轉進來的）直接過；其他來源要有 cookie，或網址帶對的 ?k= 換成 cookie"""
        if self._local():
            return True
        if LAN_ON:
            key = NET["key"]
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie") or "")
            except Exception:
                pass
            if "kos_key" in c and hmac.compare_digest(c["kos_key"].value, key):
                return True
            k = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("k")
            if k and hmac.compare_digest(k[0], key):
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", "kos_key=%s; Max-Age=315360000; Path=/; HttpOnly; SameSite=Lax" % key)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
        body = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                '<body style="background:#07060d;color:#dcd9f5;font:18px sans-serif;padding:32px;line-height:1.6">'
                '連不上：請在電腦的看板按右上角齒輪 →「手機」，用手機相機重新掃 QR code。</body>').encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        return False

    def _host_ok(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):                      # IPv6：[::1]:4173
            host = host[1:].split("]")[0]
        elif host.count(":") == 1:                    # name:port
            host = host.split(":")[0]
        if host in ("localhost", "127.0.0.1", "::1") or host in EXTRA_HOSTS or host.endswith(".ts.net"):
            return True
        try:
            ip = ipaddress.ip_address(host)
            return ip in TAILNET or (LAN_ON and ip.is_private)   # 手機連線：用區網位址連進來
        except ValueError:
            return False

    def _json(self, code, obj, zip_ok=False):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":") if zip_ok else None).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if zip_ok and len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or ""):   # 帳本約 1 MB，壓過約 150 KB
            body = gzip.compress(body, 6)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if code >= 400:                                # 出錯時可能還沒讀完對方送來的內容：這條連線不再重複用
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _icon(self, rel):
        """圖示照目前的名稱畫（改名後重新整理就換）；ETag＝字母＋尺寸"""
        try:
            letter = icon_letter((read_state() or {}).get("brand"))
        except ValueError:
            letter = "/"
        size = ICON_SIZES[rel]
        etag = '"ic-%s-%d"' % (ord(letter), size)
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        ico = rel == "app.ico"
        body = icon_ico(letter) if ico else icon_png(letter, size)
        self.send_response(200)
        self.send_header("Content-Type", "image/x-icon" if ico else "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _static(self, path):
        """靜態檔：ETag（沒變回 304）、文字檔 gzip（壓好的留在記憶體）。字型／音效幾乎不會變 → 瀏覽器快取 30 天；
        html／js／css 每次用 ETag 問一下有沒有新版（改了程式重新整理就生效）。"""
        rel = urllib.parse.unquote(path).lstrip("/") or "index.html"
        if rel in ICON_SIZES:
            return self._icon(rel)
        p = os.path.realpath(os.path.join(ROOT, rel))
        if not p.startswith(ROOT + os.sep) or not os.path.isfile(p):
            return self._json(404, {"error": "not found"})
        st = os.stat(p)
        ext = os.path.splitext(p)[1].lower()
        etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
        is_index = rel == "index.html"
        if is_index:                                   # index.html 裡的 app.js／style.css 帶上版本號，換版一定抓新檔
            ver = code_ver()
            etag = '"i-%s"' % ver
        cache = "public, max-age=2592000" if ext in (".woff2",) + AUDIO_EXT else "no-cache"
        if ext == ".json":
            cache = "no-store"
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        hit = STATIC_CACHE.get(p)
        if not hit or hit[0] != etag:
            with open(p, "rb") as f:
                raw = f.read()
            if is_index:
                raw = raw.replace(b'src="app.js"', b'src="app.js?v=' + ver.encode() + b'"').replace(b'href="style.css"', b'href="style.css?v=' + ver.encode() + b'"')
            hit = (etag, raw, gzip.compress(raw, 9) if ext in ZIP_EXT else None)
            if ext in ZIP_EXT or ext == ".woff2":
                STATIC_CACHE[p] = hit
        body = hit[1]
        self.send_response(200)
        self.send_header("Content-Type", TYPES.get(ext, "application/octet-stream"))
        if hit[2] is not None:
            self.send_header("Vary", "Accept-Encoding")
            if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body = hit[2]
                self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if not self._gate():
            return
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            if path == "/api/lan":
                return self._json(200, lan_info(self._local()))
            if path == "/api/link389":                   # 工地看板連動的狀態（齒輪 → 工地看板）
                return self._json(200, LINK.st)
            if path == "/api/lan/qr.svg":
                info = lan_info(self._local())
                if not info["url"]:
                    return self._json(404, {"error": "not on"})
                body = qr_svg(info["url"]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(body) if self.command != "HEAD" else None
            if path == "/api/update":
                return self._json(200, UPDATER.info())
            if path == "/api/sounds":
                return self._json(200, sound_list())
            if path == "/api/ledger":
                try:
                    with LOCK:
                        led = read_ledger()
                        if led and ledger_due(led):
                            write_ledger(led)
                except ValueError:
                    return self._json(500, {"error": "ledger.json 格式壞了，請從 backups/ 還原"})
                return self._json(200, led or {}, zip_ok=True)
            if path in ("/api/state", "/api/rev"):
                try:
                    state = read_state()
                except ValueError:
                    return self._json(500, {"error": "data.json 格式壞了，請從 backups/ 還原"})
                return self._json(200, state if path == "/api/state" else dict(meta(state), code=code_ver()))
            return self._json(404, {"error": "not found"})
        return self._static(path)

    do_HEAD = do_GET

    def _write_state(self):
        if not self._gate():
            return
        path = self.path.split("?")[0]
        if path == "/api/lan":
            if not (self._host_ok() and self._local() and LAN_OK):
                return self._json(403, {"error": "只有電腦本機能改"})
            try:
                on = bool(json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1000)) or b"{}").get("on"))
            except ValueError:
                return self._json(400, {"error": "bad json"})
            NET.update(lan=on, key=secrets.token_urlsafe(12) if on else "")   # 每次打開換一組新鑰匙
            with open(NET_FILE + ".tmp", "w", encoding="utf-8") as f:
                json.dump(NET, f)
            replace_file(NET_FILE + ".tmp", NET_FILE)
            self._json(200, {"ok": True, "restart": True})
            UPDATER.exit_code = UPDATER.RESTART                  # 重開才能換聽的網卡（boot.py 收到 75 會馬上再開）
            threading.Timer(0.3, self.server.shutdown).start()
            return
        if path in ("/api/update", "/api/quit"):
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            if path == "/api/update":
                return self._json(200, UPDATER.check())
            if os.environ.get("KOS_BOOT") != "1":
                return self._json(404, {"error": "not found"})
            self._json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path.startswith("/api/sounds"):
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            return self._sounds(path)
        if path.startswith("/api/ledger"):
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            return self._ledger(path)
        if path != "/api/state":
            return self._json(404, {"error": "not found"})
        if not self._host_ok():
            return self._json(403, {"error": "forbidden host"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"error": "bad size"})
        try:
            state = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return self._json(400, {"error": "bad json"})
        if not isinstance(state, dict) or not isinstance(state.get("projects"), list):
            return self._json(400, {"error": "bad state"})

        with LOCK:
            try:
                current = read_state()
            except ValueError:
                return self._json(500, {"error": "data.json 格式壞了，請從 backups/ 還原"})
            cur = meta(current)
            if current is not None and int(state.get("_rev") or 0) != cur["rev"]:
                # 這個裝置手上的是舊版本：別的裝置已經存過了，拒絕覆寫
                return self._json(409, dict(cur, error="conflict"))

            write_data(state)
        LINK.wake.set()                                  # 有連工地看板的話，馬上把這次的修改送過去
        return self._json(200, dict(meta(state), ok=True))

    def _ledger(self, path):
        """帳本：POST /api/ledger/import（內容＝記帳本匯出的 xlsx）、POST /api/ledger/ops {ops: [...]}"""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"error": "檔案最多 20 MB"})
        raw = self.rfile.read(length)
        if path == "/api/ledger/import":
            try:
                new = ledger_from_xlsx(raw)
            except (ValueError, KeyError, zipfile.BadZipFile) as e:
                return self._json(400, {"error": str(e) if isinstance(e, ValueError) else "讀不懂這個檔案，請用記帳本「設置 → 導出」的檔案"})
            with LOCK:
                try:
                    old = read_ledger()
                except ValueError:
                    return self._json(500, {"error": "ledger.json 格式壞了，請從 backups/ 還原"})
                led, stat = ledger_merge(old, new)
                ledger_due(led)
                write_ledger(led)
            return self._json(200, dict(stat, ok=True, rev=led["rev"]))
        if path == "/api/ledger/ops":
            try:
                ops = json.loads(raw.decode("utf-8")).get("ops")
            except (ValueError, AttributeError):
                return self._json(400, {"error": "bad json"})
            with LOCK:
                try:
                    led = read_ledger()
                except ValueError:
                    return self._json(500, {"error": "ledger.json 格式壞了，請從 backups/ 還原"})
                if not led:                            # 沒匯入過：從空帳本開始記
                    led = dict({k: [] for k in LED_LISTS}, rules=[], budgets={}, rev=0)
                write_ledger(ledger_ops(led, ops))
            return self._json(200, {"ok": True, "rev": led["rev"]})
        return self._json(404, {"error": "not found"})

    def _sounds(self, path):
        """音效庫：上傳、改名、刪除（移到 .trash）、復原。檔名一律過 sound_name()，只能動 sounds/ 裡的檔"""
        length = int(self.headers.get("Content-Length") or 0)
        if path == "/api/sounds":
            name = sound_name(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("name", [""])[0])
            if not name:
                return self._json(400, {"error": "檔名要是 mp3、wav、ogg 或 m4a"})
            if length <= 0 or length > MAX_SOUND:
                return self._json(413, {"error": "音檔最多 8 MB"})
            data = self.rfile.read(length)
            with LOCK:
                os.makedirs(SOUNDS, exist_ok=True)
                stem, ext = os.path.splitext(name)
                final, i = name, 2
                while sound_taken(final):
                    final, i = "%s %d%s" % (stem, i, ext), i + 1
                tmp = os.path.join(SOUNDS, ".up-" + secrets.token_hex(4))
                with open(tmp, "wb") as f:
                    f.write(data)
                replace_file(tmp, os.path.join(SOUNDS, final))
            return self._json(200, {"ok": True, "name": final})
        if length > 4000:
            return self._json(413, {"error": "bad size"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        with LOCK:
            if path == "/api/sounds/rename":
                a = sound_name(body.get("from"))
                to = str(body.get("to") or "").strip()
                if a and to and os.path.splitext(to)[1].lower() not in AUDIO_EXT:
                    to += os.path.splitext(a)[1]
                b = sound_name(to)
                if not a or not b:
                    return self._json(400, {"error": "檔名不能空白，也不能有 / \\ : * ? \" < > |"})
                if not os.path.isfile(os.path.join(SOUNDS, a)):
                    return self._json(404, {"error": "找不到這個音檔"})
                if a != b and sound_taken(b, a):
                    return self._json(409, {"error": "已經有「%s」了" % b})
                os.rename(os.path.join(SOUNDS, a), os.path.join(SOUNDS, b))
                return self._json(200, {"ok": True, "name": b})
            if path in ("/api/sounds/delete", "/api/sounds/restore"):
                n = sound_name(body.get("name"))
                if not n:
                    return self._json(400, {"error": "bad name"})
                live, dead = os.path.join(SOUNDS, n), os.path.join(TRASH, n)
                if path.endswith("delete"):
                    if not os.path.isfile(live):
                        return self._json(404, {"error": "找不到這個音檔"})
                    os.makedirs(TRASH, exist_ok=True)
                    replace_file(live, dead)
                    old = sorted((os.path.getmtime(os.path.join(TRASH, x)), x) for x in os.listdir(TRASH))
                    for _, x in old[:-30]:
                        os.remove(os.path.join(TRASH, x))
                    return self._json(200, {"ok": True})
                if not os.path.isfile(dead):
                    return self._json(404, {"error": "已經救不回來了"})
                if sound_taken(n):
                    return self._json(409, {"error": "已經有「%s」了" % n})
                replace_file(dead, live)
                return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})

    do_PUT = _write_state
    do_POST = _write_state


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"          # Windows 的 SO_REUSEADDR 會讓兩個程式搶同一個 port，改用獨佔

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    try:
        server = Server(("0.0.0.0" if LAN_ON else "127.0.0.1", PORT), Handler)
    except OSError:
        LAN_ON = False
        server = Server(("127.0.0.1", PORT), Handler)
    print("LIFE//OS Life Dashboard → http://localhost:%d/  data: %s" % (PORT, DATA_DIR), flush=True)
    UPDATER.server = server
    if UPDATER.enabled:
        threading.Thread(target=UPDATER.loop, daemon=True).start()
    threading.Thread(target=LINK.loop, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    sys.exit(UPDATER.exit_code)
